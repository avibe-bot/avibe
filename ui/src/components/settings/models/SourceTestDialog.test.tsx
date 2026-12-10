// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ToastProvider } from '@/context/ToastProvider';
import i18n from '@/i18n';
import { ApiCallError, modelsApi } from './modelsApi';
import type {
  SourceMutationLanding,
  SourceMutationLandingReads,
  SourceMutationSettlement,
  TrackSourceMutation,
} from './mutationSettlement';
import { readyRegion, unreadRegion } from './regionRead';
import { SourceTestDialog } from './SourceTestDialog';
import { CONTRACT_VERSION, type Source, type SourceProbeResult } from './types';

const source: Source = {
  id: 'src_test0001', kind: 'api_key', vendor: 'custom', display_name: 'My relay',
  protocol: 'openai_chat', base_url: 'https://relay.example/v1', supply_channel: 'hub',
  billing: 'metered', state: { status: 'standby', retry_at: null, detail_key: null },
  credential_ref: 'cred_test001', verification_pending: 'vp_original', credential_generation: 'vp_original',
  last_discovered_at: null,
  models: ['first-model', 'gpt-5.6-luna', 'manual-model'].map((id) => ({
    id, display_name: null, origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null,
  })),
};
const answer = (patch: Partial<SourceProbeResult> = {}): SourceProbeResult => ({
  source_id: source.id, model_id: 'gpt-5.6-luna', protocol: 'openai_chat',
  reachable: true, latency_ms: 123, error: null, ...patch,
});
const landing = (sources: Source[] = [source]): SourceMutationLandingReads => ({
  sources: readyRegion(sources), supply: readyRegion([]), chains: readyRegion({}),
  runtime: readyRegion({
    contract_version: CONTRACT_VERSION,
    manifest: { name: 'cliproxyapi', resolution: 'unresolved', assets: [] },
    status: { verified: false, health: 'not_started' },
  }),
});
const settlement = {
  unread: vi.fn(),
  gone: vi.fn().mockResolvedValue(null),
} as unknown as SourceMutationSettlement;
const track: TrackSourceMutation = (work) => work(source, settlement);
const stubResizeObserver = () => {
  const callbacks: ResizeObserverCallback[] = [];
  vi.stubGlobal('ResizeObserver', class {
    constructor(cb: ResizeObserverCallback) { callbacks.push(cb); }
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  return () => {
    act(() => {
      for (const cb of callbacks) cb([], {} as ResizeObserver);
    });
  };
};
const view = (current = source, trackMutation: TrackSourceMutation = track) => <ToastProvider><I18nextProvider i18n={i18n}>
  <SourceTestDialog source={current} onClose={vi.fn()} trackMutation={trackMutation} />
</I18nextProvider></ToastProvider>;

let clipboardWrite: ReturnType<typeof vi.fn>;
let execCommandSpy: ReturnType<typeof vi.fn>;
let originalClipboard: PropertyDescriptor | undefined;
let originalExecCommand: typeof document.execCommand | undefined;

beforeEach(async () => {
  vi.mocked(settlement.unread).mockReset().mockResolvedValue(landing());
  await i18n.changeLanguage('en');
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  Element.prototype.scrollIntoView = vi.fn();
  // Isolate both native and fallback clipboard paths so tests never touch the host clipboard.
  clipboardWrite = vi.fn().mockResolvedValue(undefined);
  originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText: clipboardWrite },
  });
  originalExecCommand = document.execCommand;
  execCommandSpy = vi.fn(() => false);
  document.execCommand = execCommandSpy as unknown as typeof document.execCommand;
});
afterEach(() => {
  cleanup();
  if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
  else delete (navigator as { clipboard?: unknown }).clipboard;
  if (originalExecCommand) document.execCommand = originalExecCommand;
  else delete (document as { execCommand?: unknown }).execCommand;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('SourceTestDialog', () => {
  it('does no work until the user starts and invokes only the chosen source/model', async () => {
    const probe = vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({ model_id: 'manual-model' }));
    const refresh = vi.spyOn(modelsApi, 'refreshSource');
    render(view());
    expect(screen.getByRole('combobox').textContent).toContain('gpt-5.6-luna');
    expect(probe).not.toHaveBeenCalled();
    const user = userEvent.setup();
    await user.click(screen.getByRole('combobox'));
    await user.click(await screen.findByRole('option', { name: 'manual-model' }));
    await user.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByText(/manual-model responded successfully/);
    expect(probe).toHaveBeenCalledExactlyOnceWith(source.id, 'manual-model');
    expect(refresh).not.toHaveBeenCalled();
  });

  it.each([
    ['cooldown', 'models.source.cooldown.server_error', 'standby', false],
    ['cooldown', 'models.source.cooldown.server_error', 'cooldown', true],
    ['needs_action', 'models.source.needs_action.credential_revoked', 'standby', false],
    ['needs_action', 'models.source.needs_action.credential_revoked', 'needs_action', true],
    ['error', 'models.source.error.unclassified', 'standby', false],
    ['error', 'models.source.error.unclassified', 'error', true],
    ['error', 'models.source.error.unclassified', 'needs_action', true],
  ] as const)('hints before testing a %s source and reports whether %s remains blocked', async (initial, detailKey, landed, warned) => {
    const blocked: Source = { ...source, state: { status: initial, retry_at: null, detail_key: detailKey } };
    vi.mocked(settlement.unread).mockResolvedValue(landing([{
      ...blocked,
      state: landed === 'standby'
        ? { status: 'standby', retry_at: null, detail_key: null }
        : { status: landed, retry_at: null, detail_key: detailKey },
    }]));
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    render(view(blocked));
    expect(screen.getByText(/makes this provider available again right away/)).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    const reported = await screen.findByText(/responded successfully/);
    expect(reported.textContent?.includes('still marked unavailable')).toBe(warned);
  });

  it.each(['standby', 'active'] as const)('omits the recovery hint when a %s source is not blocked', (status) => {
    render(view({ ...source, state: { status, retry_at: null, detail_key: null } }));
    expect(screen.queryByText(/makes this provider available again right away/)).toBeNull();
  });

  it('keeps the result when success clears pending verification', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    const rendered = render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByText(/responded successfully/);
    rendered.rerender(view({ ...source, verification_pending: null }));
    expect(screen.getByText(/responded successfully/)).toBeTruthy();
  });

  it.each([
    ['a replacement credential', { credential_ref: 'cred_new', verification_pending: 'vp_new', credential_generation: 'vp_new' }],
    ['a verified same-handle reauthentication', { verification_pending: null, credential_generation: 'vp_new' }],
  ])('cannot show a late success for %s', async (_name, replacement) => {
    let resolve!: (result: SourceProbeResult) => void;
    vi.spyOn(modelsApi, 'probeSource').mockReturnValue(new Promise((done) => { resolve = done; }));
    const rendered = render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    rendered.rerender(view({ ...source, ...replacement }));
    resolve(answer());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Run test' }).hasAttribute('disabled')).toBe(false));
    expect(screen.queryByText(/responded successfully/)).toBeNull();
  });

  it('explains unavailable results without losing the selected model or provider', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockRejectedValue(new Error('unavailable'));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    expect((await screen.findByRole('alert')).textContent).toContain('Your provider is still saved');
    expect(screen.getByRole('combobox').textContent).toContain('gpt-5.6-luna');
    expect(settlement.unread).toHaveBeenCalledTimes(1);
  });

  it.each([true, false])('publishes no result before reconciliation completes: reachable=%s', async (reachable) => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({ reachable }));
    let resolve!: (value: SourceMutationLanding) => void;
    vi.mocked(settlement.unread).mockReturnValue(new Promise((done) => { resolve = done; }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await waitFor(() => expect(settlement.unread).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    resolve(landing());
    expect((await screen.findByRole('status')).textContent).toContain('gpt-5.6-luna');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it.each([true, false])('does not retry or publish a result after rejected reconciliation: reachable=%s', async (reachable) => {
    const probe = vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({ reachable }));
    vi.mocked(settlement.unread).mockRejectedValue(new Error('Source list unavailable'));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('alert');
    expect(screen.queryByRole('status')).toBeNull();
    expect(settlement.unread).toHaveBeenCalledTimes(1);
    expect(probe).toHaveBeenCalledTimes(1);
  });

  it.each(['unread', 'superseded', 'deleted', 'credential', 'reauth', 'verified-reauth', 'base_url', 'protocol', 'model'])('requires a current matching Source after reconciliation: %s', async (change) => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    const current = { ...source };
    if (change === 'credential') current.credential_ref = 'cred_replacement';
    // A same-handle reauthentication keeps the ref and mints a new generation, which verification keeps.
    if (change === 'reauth') Object.assign(current, { verification_pending: 'vp_replacement', credential_generation: 'vp_replacement' });
    if (change === 'verified-reauth') Object.assign(current, { verification_pending: null, credential_generation: 'vp_replacement' });
    if (change === 'base_url') current.base_url = 'https://other.example/v1';
    if (change === 'protocol') current.protocol = 'anthropic';
    if (change === 'model') current.models = [];
    const reads = landing(change === 'deleted' ? [] : [current]);
    if (change === 'unread') reads.sources = unreadRegion();
    // `superseded`: a newer read took the surface over, so this mutation's own
    // read never published one — indistinguishable here from a read it could
    // not complete, and equally unable to confirm the probe.
    const result: SourceMutationLanding = change === 'superseded' ? null : reads;
    vi.mocked(settlement.unread).mockResolvedValue(result);
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('alert');
    expect(screen.queryByRole('status')).toBeNull();
    expect(settlement.unread).toHaveBeenCalledTimes(1);
  });

  it('accepts reconciliation that clears the tested credential marker', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    vi.mocked(settlement.unread).mockResolvedValue(landing([{ ...source, verification_pending: null }]));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByText(/responded successfully/);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('invalidates a reconciliation result when the dialog identity changes while it waits', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    let resolve!: (value: SourceMutationLanding) => void;
    vi.mocked(settlement.unread).mockReturnValue(new Promise((done) => { resolve = done; }));
    const rendered = render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await waitFor(() => expect(settlement.unread).toHaveBeenCalledTimes(1));
    rendered.rerender(view({ ...source, credential_ref: 'cred_new', verification_pending: 'vp_new', credential_generation: 'vp_new' }));
    resolve(landing());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Run test' }).hasAttribute('disabled')).toBe(false));
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('replaces an unconfirmed status only after a new explicit test settles', async () => {
    const probe = vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    vi.mocked(settlement.unread).mockRejectedValueOnce(new Error('unavailable'));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('alert');
    expect(probe).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByText(/responded successfully/);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(probe).toHaveBeenCalledTimes(2);
    expect(settlement.unread).toHaveBeenCalledTimes(2);
  });

  it.each(['remove', 'retire', 'empty'])('clears a completed result when inventory changes selection: %s', async (change) => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    const rendered = render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByText(/responded successfully/);
    const models = change === 'empty' ? [] : change === 'remove'
      ? source.models.filter((model) => model.id !== 'gpt-5.6-luna')
      : source.models.map((model) => ({ ...model, retired: model.id === 'gpt-5.6-luna' }));
    rendered.rerender(view({ ...source, models }));
    expect(screen.queryByRole('status')).toBeNull();
    if (change !== 'empty') expect(screen.getByRole('combobox').textContent).toContain('first-model');
  });

  it('rejects a late result after inventory chooses a different model', async () => {
    let resolve!: (result: SourceProbeResult) => void;
    vi.spyOn(modelsApi, 'probeSource').mockReturnValue(new Promise((done) => { resolve = done; }));
    const rendered = render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    rendered.rerender(view({ ...source, models: source.models.filter((model) => model.id !== 'gpt-5.6-luna') }));
    resolve(answer());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Run test' }).hasAttribute('disabled')).toBe(false));
    expect(screen.getByRole('combobox').textContent).toContain('first-model');
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('preserves a result across inventory updates that retain the selected model', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    const rendered = render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByText(/responded successfully/);
    rendered.rerender(view({ ...source, models: [...source.models].reverse() }));
    expect(screen.getByRole('combobox').textContent).toContain('gpt-5.6-luna');
    expect(screen.getByText(/responded successfully/)).toBeTruthy();
  });

  it.each([
    [true, 'model-hub-ink-mint', 'text-destructive-ink'],
    [false, 'text-destructive-ink', 'model-hub-ink-mint'],
  ] as const)('colours the result by outcome: reachable=%s', async (reachable, shown, absent) => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({ reachable }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    const reported = await screen.findByRole('status');
    expect(reported.classList.contains(shown)).toBe(true);
    expect(reported.classList.contains(absent)).toBe(false);
    expect(reported.querySelector('svg')?.getAttribute('aria-hidden')).toBe('true');
    expect(reported.textContent).toMatch(reachable ? /responded successfully/ : /did not pass this test/);
  });

  it('lets an empty inventory exit to the existing manual model editor', () => {
    render(view({ ...source, models: [] }));
    expect(screen.getByText(/add a model ID manually/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Run test' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getAllByRole('button', { name: 'Close' }).length).toBeGreaterThan(0);
  });

  it.each((['en', 'zh'] as const).flatMap((lng) => [
    { lng, kind: 'api_key' as const, shown: 'settings.models.sourceTest.hint', hidden: 'settings.models.sourceTest.subscriptionHint' },
    { lng, kind: 'subscription' as const, shown: 'settings.models.sourceTest.subscriptionHint', hidden: 'settings.models.sourceTest.hint' },
  ]))('shows the $kind cost hint in $lng', ({ lng, kind, shown, hidden }) => {
    const locale = i18n.cloneInstance({ lng });
    const target: Source = kind === 'subscription'
      ? { ...source, kind: 'subscription', vendor: 'openai', display_name: 'ChatGPT Pro', billing: 'monthly', base_url: null }
      : source;
    render(<ToastProvider><I18nextProvider i18n={locale}>
      <SourceTestDialog source={target} onClose={vi.fn()} trackMutation={track} />
    </I18nextProvider></ToastProvider>);
    expect(screen.getByText(locale.t(shown as never))).toBeTruthy();
    expect(screen.queryByText(locale.t(hidden as never))).toBeNull();
  });

  it('omits the provider response block when older servers omit provider_response', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer());
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('status');
    expect(screen.queryByText('Provider response')).toBeNull();
    expect(document.querySelector('[data-provider-response]')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Copy' })).toBeNull();
  });

  it.each(['api_key', 'subscription'] as const)('shows and copies the provider response on a passing %s test', async (kind) => {
    const target: Source = kind === 'subscription'
      ? { ...source, kind: 'subscription', vendor: 'openai', display_name: 'ChatGPT Pro', billing: 'monthly', base_url: null }
      : source;
    vi.mocked(settlement.unread).mockResolvedValue(landing([target]));
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: true,
      latency_ms: 340,
      provider_response: {
        reached: true,
        http_status: 200,
        stage: 'success',
        error_type: null,
        error_message: null,
        reply_excerpt: 'Pong!',
        local_error: null,
        elapsed_ms: 340,
      },
    }));
    const trackTarget: TrackSourceMutation = (work) => work(target, settlement);
    render(view(target, trackTarget));
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByText(/responded successfully/);
    expect(screen.getByText('Provider response')).toBeTruthy();
    const box = document.querySelector('[data-provider-response]');
    expect(box?.textContent).toBe('200 · Pong!');

    await userEvent.click(screen.getByRole('button', { name: 'Copy' }));
    await waitFor(() => expect(clipboardWrite).toHaveBeenCalledWith('200 · Pong!'));
    expect(execCommandSpy).not.toHaveBeenCalled();
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeTruthy();
  });

  it.each([
    { lng: 'en' as const, expectedLine: 'did not pass this test: Request refused', copyLabel: 'Copy' },
    { lng: 'zh' as const, expectedLine: '本次测试未通过：请求被拒绝', copyLabel: '复制' },
  ])('shows request-refused reading and 403 provider error in $lng and copies verbatim', async ({ lng, expectedLine, copyLabel }) => {
    await i18n.changeLanguage(lng);
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: false,
      latency_ms: 225,
      error: 'models.probe.request_refused',
      provider_response: {
        reached: true,
        http_status: 403,
        stage: 'provider',
        error_type: 'forbidden',
        error_message: 'Request not allowed',
        reply_excerpt: null,
        local_error: null,
        elapsed_ms: 225,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: i18n.t('settings.models.sourceTest.run') }));
    expect((await screen.findByRole('status')).textContent).toContain(expectedLine);
    const box = document.querySelector('[data-provider-response]');
    expect(box?.textContent).toBe('403 forbidden · Request not allowed');

    await userEvent.click(screen.getByRole('button', { name: copyLabel }));
    await waitFor(() => expect(clipboardWrite).toHaveBeenCalledWith('403 forbidden · Request not allowed'));
  });

  it.each([
    {
      label: 'success with empty reply_excerpt',
      reachable: true,
      provider_response: {
        reached: true, http_status: 200, stage: 'success' as const,
        error_type: null, error_message: null, reply_excerpt: null, local_error: null, elapsed_ms: 190,
      },
      expected: '200',
    },
    {
      label: 'provider error without error_type',
      reachable: false,
      provider_response: {
        reached: true, http_status: 500, stage: 'provider' as const,
        error_type: null, error_message: 'Internal server error', reply_excerpt: null, local_error: null, elapsed_ms: 150,
      },
      expected: '500 · Internal server error',
    },
    {
      label: 'parse error after HTTP response',
      reachable: false,
      provider_response: {
        reached: true, http_status: 200, stage: 'parse' as const,
        error_type: null, error_message: null, reply_excerpt: null, local_error: 'Invalid JSON response', elapsed_ms: 110,
      },
      expected: '200 · Invalid JSON response',
    },
  ])('formats $label in the provider response box', async ({ reachable, provider_response, expected }) => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable,
      error: reachable ? null : 'models.source.cooldown.server_error',
      provider_response,
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('status');
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(expected);
  });

  it.each((['en', 'zh'] as const).flatMap((lng) => [
    { lng, stage: 'network' as const, local_error: 'Connection refused', leadKey: 'settings.models.sourceTest.unreached.network' },
    { lng, stage: 'timeout' as const, local_error: 'Timed out after 30s', leadKey: 'settings.models.sourceTest.unreached.timeout' },
    { lng, stage: 'credential' as const, local_error: 'Credential missing', leadKey: 'settings.models.sourceTest.unreached.credential' },
    { lng, stage: 'engine' as const, local_error: null, leadKey: 'settings.models.sourceTest.unreached.engine' },
  ]))('explains unreached $stage failure with low-level text in $lng', async ({ lng, stage, local_error, leadKey }) => {
    await i18n.changeLanguage(lng);
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: false,
      latency_ms: 6,
      error: 'models.source.backoff.connection_failed',
      provider_response: {
        reached: false,
        http_status: null,
        stage,
        error_type: null,
        error_message: null,
        reply_excerpt: null,
        local_error,
        elapsed_ms: 6,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: i18n.t('settings.models.sourceTest.run') }));
    await screen.findByRole('status');
    expect(screen.getByText(i18n.t('settings.models.sourceTest.providerResponse'))).toBeTruthy();
    const lead = i18n.t(leadKey as never);
    const expected = local_error ? `${lead}\n${local_error}` : lead;
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(expected);
  });

  it('shows top-level provider_response attached to a pre-admission 503 engine_down error', async () => {
    const err = new ApiCallError('engine_down', undefined, true, [], [], [], 503);
    err.providerResponse = {
      reached: false,
      http_status: null,
      stage: 'engine',
      error_type: null,
      error_message: null,
      reply_excerpt: null,
      local_error: 'Model Hub engine is not running',
      elapsed_ms: 4,
    };
    vi.spyOn(modelsApi, 'probeSource').mockRejectedValue(err);
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    expect((await screen.findByRole('alert')).textContent).toContain('Your provider is still saved');
    expect(screen.getByText('Provider response')).toBeTruthy();
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(
      'Model Hub unavailable\nModel Hub engine is not running',
    );
  });

  it('shows and copies fallback details when probe fails with an ApiCallError carrying no provider_response', async () => {
    const err = new ApiCallError('mapping_target_unavailable', 'Target route is not ready', true, [], [], [], 409);
    vi.spyOn(modelsApi, 'probeSource').mockRejectedValue(err);
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    expect((await screen.findByRole('alert')).textContent).toContain('Your provider is still saved');
    expect(screen.getByText('Provider response')).toBeTruthy();
    const expected = 'No response received from the provider\nHTTP 409 · mapping_target_unavailable · Target route is not ready';
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(expected);

    await userEvent.click(screen.getByRole('button', { name: 'Copy' }));
    await waitFor(() => expect(clipboardWrite).toHaveBeenCalledWith(expected));
  });

  it('shows and copies fallback details when probe throws a plain Error', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockRejectedValue(new TypeError('Failed to fetch'));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    expect((await screen.findByRole('alert')).textContent).toContain('Your provider is still saved');
    const expected = 'No response received from the provider\nFailed to fetch';
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(expected);

    await userEvent.click(screen.getByRole('button', { name: 'Copy' }));
    await waitFor(() => expect(clipboardWrite).toHaveBeenCalledWith(expected));
  });

  it('keeps a completed probe provider_response when reconciliation returns null', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: false,
      latency_ms: 225,
      error: 'models.probe.request_refused',
      provider_response: {
        reached: true,
        http_status: 403,
        stage: 'provider',
        error_type: 'forbidden',
        error_message: 'Request not allowed',
        reply_excerpt: null,
        local_error: null,
        elapsed_ms: 225,
      },
    }));
    vi.mocked(settlement.unread).mockResolvedValue(null);
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    expect((await screen.findByRole('alert')).textContent).toContain('Your provider is still saved');
    expect(screen.queryByRole('status')).toBeNull();
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(
      '403 forbidden · Request not allowed',
    );
  });

  it('keeps a completed probe provider_response when reconciliation rejects', async () => {
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: false,
      latency_ms: 225,
      error: 'models.probe.request_refused',
      provider_response: {
        reached: true,
        http_status: 403,
        stage: 'provider',
        error_type: 'forbidden',
        error_message: 'Request not allowed',
        reply_excerpt: null,
        local_error: null,
        elapsed_ms: 225,
      },
    }));
    vi.mocked(settlement.unread).mockRejectedValue(new Error('reconcile failed'));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    expect((await screen.findByRole('alert')).textContent).toContain('Your provider is still saved');
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(
      '403 forbidden · Request not allowed',
    );
  });

  it('wraps a 400-character unbroken provider message without horizontal scroll and copies verbatim', async () => {
    const longToken = 'x'.repeat(400);
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: false,
      latency_ms: 225,
      error: 'models.source.cooldown.server_error',
      provider_response: {
        reached: true,
        http_status: 403,
        stage: 'provider',
        error_type: 'forbidden',
        error_message: longToken,
        reply_excerpt: null,
        local_error: null,
        elapsed_ms: 225,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('status');
    const pre = document.querySelector('[data-provider-response]');
    expect(pre).not.toBeNull();
    const expected = `403 forbidden · ${longToken}`;
    expect(pre?.textContent).toBe(expected);
    expect(pre?.className).toContain('whitespace-pre-wrap');
    expect(pre?.className).toContain('break-words');
    expect(pre?.className).toContain('[overflow-wrap:anywhere]');
    expect(pre?.className).toContain('min-w-0');
    expect(pre?.className).toContain('overflow-y-auto');
    expect(pre?.className).not.toContain('overflow-x-auto');
    expect(pre?.className).not.toContain('whitespace-nowrap');

    await userEvent.click(screen.getByRole('button', { name: 'Copy' }));
    await waitFor(() => expect(clipboardWrite).toHaveBeenCalledWith(expected));
  });

  it('renders pretty-printed response body with overflow-driven fold/expand toggle and copies the whole body while folded', async () => {
    const body = JSON.stringify({
      id: 'msg_019a2f',
      type: 'message',
      role: 'assistant',
      model: 'claude-sonnet-5',
      content: [{ type: 'text', text: 'Pong!' }],
      stop_reason: 'end_turn',
      usage: { input_tokens: 12, output_tokens: 3 },
    }, null, 2);
    const triggerResize = stubResizeObserver();
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: true,
      latency_ms: 340,
      provider_response: {
        reached: true,
        http_status: 200,
        stage: 'success',
        error_type: null,
        error_message: null,
        reply_excerpt: 'Pong!',
        local_error: null,
        elapsed_ms: 340,
        body,
        body_format: 'json',
        truncated: false,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('status');
    const expected = `200\n${body}`;
    const pre = document.querySelector('[data-provider-response]') as HTMLPreElement;
    expect(pre?.textContent).toBe(expected);
    expect(pre?.getAttribute('data-expanded')).toBe('false');
    expect(pre?.className).toContain('max-h-44');
    expect(document.querySelector('[data-provider-response-truncated]')).toBeNull();

    // Simulate real browser overflow measurement (e.g. 352px content in 176px folded box).
    Object.defineProperty(pre, 'scrollHeight', { configurable: true, value: 352 });
    Object.defineProperty(pre, 'clientHeight', { configurable: true, value: 176 });
    triggerResize();

    await userEvent.click(screen.getByRole('button', { name: 'Copy' }));
    await waitFor(() => expect(clipboardWrite).toHaveBeenCalledWith(expected));

    const expandBtn = await screen.findByRole('button', { name: 'Expand' });
    expect(expandBtn.getAttribute('aria-expanded')).toBe('false');
    await userEvent.click(expandBtn);
    expect(pre.getAttribute('data-expanded')).toBe('true');
    expect(pre.className).not.toContain('max-h-44');
    const collapseBtn = screen.getByRole('button', { name: 'Collapse' });
    expect(collapseBtn.getAttribute('aria-expanded')).toBe('true');

    await userEvent.click(collapseBtn);
    expect(pre.getAttribute('data-expanded')).toBe('false');
    expect(pre.className).toContain('max-h-44');
  });

  it('shows Expand when a short-char body overflows at narrow width and hides it when unclipped on resize', async () => {
    const body = JSON.stringify({
      error: { type: 'forbidden', message: 'Request not allowed for this workspace tier on narrow phone viewport' },
    }, null, 2);
    expect(body.length).toBeLessThan(200);
    const triggerResize = stubResizeObserver();
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: false,
      latency_ms: 225,
      error: 'models.probe.request_refused',
      provider_response: {
        reached: true,
        http_status: 403,
        stage: 'provider',
        error_type: 'forbidden',
        error_message: 'Request not allowed for this workspace tier on narrow phone viewport',
        reply_excerpt: null,
        local_error: null,
        elapsed_ms: 225,
        body,
        body_format: 'json',
        truncated: false,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('status');
    const pre = document.querySelector('[data-provider-response]') as HTMLPreElement;

    // Clipped at 390px phone width -> Expand appears.
    Object.defineProperty(pre, 'scrollHeight', { configurable: true, value: 220 });
    Object.defineProperty(pre, 'clientHeight', { configurable: true, value: 176 });
    triggerResize();
    expect(await screen.findByRole('button', { name: 'Expand' })).toBeTruthy();

    // Resized wider so the whole body fits -> dead Expand disappears.
    Object.defineProperty(pre, 'scrollHeight', { configurable: true, value: 140 });
    Object.defineProperty(pre, 'clientHeight', { configurable: true, value: 140 });
    triggerResize();
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Expand' })).toBeNull());
  });

  it('does not show a dead Expand button on a long-char body that fits without clipping', async () => {
    const longSingleBlock = JSON.stringify({ message: 'a'.repeat(320) }, null, 2);
    expect(longSingleBlock.length).toBeGreaterThan(320);
    const triggerResize = stubResizeObserver();
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: true,
      latency_ms: 180,
      provider_response: {
        reached: true,
        http_status: 200,
        stage: 'success',
        error_type: null,
        error_message: null,
        reply_excerpt: 'a',
        local_error: null,
        elapsed_ms: 180,
        body: longSingleBlock,
        body_format: 'json',
        truncated: false,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('status');
    const pre = document.querySelector('[data-provider-response]') as HTMLPreElement;
    Object.defineProperty(pre, 'scrollHeight', { configurable: true, value: 130 });
    Object.defineProperty(pre, 'clientHeight', { configurable: true, value: 130 });
    triggerResize();
    await act(async () => {
      await new Promise((resolve) => requestAnimationFrame(() => resolve(undefined)));
    });
    expect(screen.queryByRole('button', { name: 'Expand' })).toBeNull();
  });

  it('renders 403 JSON response body verbatim with request-refused reading in zh and en', async () => {
    const body = JSON.stringify({ error: { type: 'forbidden', message: 'Request not allowed' } }, null, 2);
    await i18n.changeLanguage('zh');
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: false,
      latency_ms: 225,
      error: 'models.probe.request_refused',
      provider_response: {
        reached: true,
        http_status: 403,
        stage: 'provider',
        error_type: 'forbidden',
        error_message: 'Request not allowed',
        reply_excerpt: null,
        local_error: null,
        elapsed_ms: 225,
        body,
        body_format: 'json',
        truncated: false,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: i18n.t('settings.models.sourceTest.run') }));
    expect((await screen.findByRole('status')).textContent).toContain('本次测试未通过：请求被拒绝');
    const expected = `403\n${body}`;
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(expected);
    expect(screen.queryByRole('button', { name: '展开' })).toBeNull();

    await userEvent.click(screen.getByRole('button', { name: '复制' }));
    await waitFor(() => expect(clipboardWrite).toHaveBeenCalledWith(expected));
  });

  it.each([
    { lng: 'en' as const, badge: 'Truncated' },
    { lng: 'zh' as const, badge: '已截断' },
  ])('renders a truncated incomplete JSON prefix without reparsing and marks it in $lng', async ({ lng, badge }) => {
    await i18n.changeLanguage(lng);
    const incompletePrefix = '{"id": "msg_big", "content": [{"type": "text", "text": "partial';
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      reachable: true,
      latency_ms: 410,
      provider_response: {
        reached: true,
        http_status: 200,
        stage: 'success',
        error_type: null,
        error_message: null,
        reply_excerpt: 'partial',
        local_error: null,
        elapsed_ms: 410,
        body: incompletePrefix,
        body_format: 'json',
        truncated: true,
      },
    }));
    render(view());
    await userEvent.click(screen.getByRole('button', { name: i18n.t('settings.models.sourceTest.run') }));
    await screen.findByRole('status');
    expect(document.querySelector('[data-provider-response-truncated]')?.textContent).toBe(badge);
    expect(document.querySelector('[data-provider-response]')?.textContent).toBe(`200\n${incompletePrefix}`);
  });

  it.each([
    { lng: 'en' as const, kind: 'api_key' as const, expected: "Long conversations send only what's new" },
    { lng: 'zh' as const, kind: 'api_key' as const, expected: '长对话只发送新增内容' },
    { lng: 'en' as const, kind: 'subscription' as const, expected: "Long conversations send only what's new" },
    { lng: 'zh' as const, kind: 'subscription' as const, expected: '长对话只发送新增内容' },
  ])('renders neutral continuation line when verified for $kind in $lng', async ({ lng, kind, expected }) => {
    await i18n.changeLanguage(lng);
    const responsesSource: Source = kind === 'subscription'
      ? { ...source, kind: 'subscription', vendor: 'openai', display_name: 'ChatGPT Pro', protocol: 'openai_responses', billing: 'monthly', base_url: null }
      : { ...source, protocol: 'openai_responses' };
    vi.mocked(settlement.unread).mockResolvedValue(landing([responsesSource]));
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      protocol: 'openai_responses',
      reachable: true,
      responses_continuation: 'ws_verified',
    }));
    const trackResponses: TrackSourceMutation = (work) => work(responsesSource, settlement);
    render(view(responsesSource, trackResponses));
    await userEvent.click(screen.getByRole('button', { name: i18n.t('settings.models.sourceTest.run') }));
    await screen.findByRole('status');
    const line = document.querySelector('[data-responses-continuation="ws_verified"]');
    expect(line?.textContent).toBe(expected);
    expect(line?.querySelector('svg')).toBeNull();
    expect(line?.classList.contains('text-muted')).toBe(true);
    expect(line?.classList.contains('text-destructive-ink')).toBe(false);
    expect(line?.classList.contains('model-hub-ink-gold')).toBe(false);
  });

  it('omits the continuation line when reconciliation is unconfirmed', async () => {
    const responsesSource: Source = { ...source, protocol: 'openai_responses' };
    vi.mocked(settlement.unread).mockResolvedValue(null);
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      protocol: 'openai_responses',
      reachable: true,
      responses_continuation: 'ws_verified',
    }));
    const trackResponses: TrackSourceMutation = (work) => work(responsesSource, settlement);
    render(view(responsesSource, trackResponses));
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('alert');
    expect(document.querySelector('[data-responses-continuation]')).toBeNull();
  });

  it.each([
    { label: 'http_full_history', protocol: 'openai_responses' as const, reachable: true, continuation: 'http_full_history' as const, httpStatus: 200 },
    { label: 'not_verified', protocol: 'openai_responses' as const, reachable: true, continuation: 'not_verified' as const, httpStatus: 200 },
    { label: 'absent on older servers', protocol: 'openai_responses' as const, reachable: true, continuation: undefined, httpStatus: 200 },
    { label: 'null from server', protocol: 'openai_responses' as const, reachable: true, continuation: null, httpStatus: 200 },
    { label: '101 status alone without verified contract field', protocol: 'openai_responses' as const, reachable: true, continuation: undefined, httpStatus: 101 },
    { label: 'unrecognized enum value', protocol: 'openai_responses' as const, reachable: true, continuation: '101' as never, httpStatus: 101 },
    { label: 'non-Responses protocol', protocol: 'openai_chat' as const, reachable: true, continuation: 'ws_verified' as const, httpStatus: 200 },
    { label: 'failed Responses probe', protocol: 'openai_responses' as const, reachable: false, continuation: 'ws_verified' as const, httpStatus: 403 },
  ])('omits the continuation line when $label', async ({ protocol, reachable, continuation, httpStatus }) => {
    const target: Source = { ...source, protocol };
    vi.mocked(settlement.unread).mockResolvedValue(landing([target]));
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({
      protocol,
      reachable,
      error: reachable ? null : 'models.probe.request_refused',
      responses_continuation: continuation,
      provider_response: {
        reached: true,
        http_status: httpStatus,
        stage: reachable ? 'success' : 'provider',
        error_type: null,
        error_message: null,
        reply_excerpt: reachable ? 'Pong!' : null,
        local_error: null,
        elapsed_ms: 123,
      },
    }));
    const trackTarget: TrackSourceMutation = (work) => work(target, settlement);
    render(view(target, trackTarget));
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await screen.findByRole('status');
    expect(document.querySelector('[data-responses-continuation]')).toBeNull();
  });

  it('uses explicit test_models transport IDs instead of grouped Source.models rows, including opaque member IDs', async () => {
    const groupedSource: Source = {
      ...source,
      kind: 'subscription',
      vendor: 'gemini',
      models: [
        { id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', origin: 'discovered', reasoning_efforts: ['low', 'medium', 'high', 'xhigh'], reasoning_efforts_source: 'upstream' },
      ],
      test_models: [
        { id: 'opaque-member-x7', display_name: null, origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null },
        { id: 'opaque-member-retired', display_name: null, origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null, retired: true },
      ],
    };
    vi.mocked(settlement.unread).mockResolvedValue(landing([groupedSource]));
    const probe = vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({ model_id: 'opaque-member-x7' }));
    const trackTarget: TrackSourceMutation = (work) => work(groupedSource, settlement);

    render(view(groupedSource, trackTarget));
    const combo = screen.getByRole('combobox');
    expect(combo.textContent).toContain('opaque-member-x7');
    expect(combo.textContent).not.toContain('gemini-4-hydrogen');

    await userEvent.click(combo);
    expect(screen.getByRole('option', { name: 'opaque-member-x7' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'gemini-4-hydrogen' })).toBeNull();
    expect(screen.queryByRole('option', { name: 'opaque-member-retired' })).toBeNull();
    await userEvent.keyboard('{Escape}');

    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    await waitFor(() => expect(probe).toHaveBeenCalledWith(groupedSource.id, 'opaque-member-x7'));
    expect((await screen.findByRole('status')).textContent).toContain('opaque-member-x7');
  });

  it('treats an explicit empty test_models array as no test options instead of falling back to grouped models', () => {
    const emptyTestSource: Source = {
      ...source,
      models: [
        { id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', origin: 'discovered', reasoning_efforts: ['low', 'medium', 'high', 'xhigh'], reasoning_efforts_source: 'upstream' },
      ],
      test_models: [],
    };
    render(view(emptyTestSource));
    expect((screen.getByRole('button', { name: 'Run test' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/no models|没有可测试/i)).toBeTruthy();
  });

  it('marks a grouped Source probe unconfirmed when reconciled test_models removes the probed opaque member', async () => {
    const groupedSource: Source = {
      ...source,
      models: [
        { id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', origin: 'discovered', reasoning_efforts: ['high'], reasoning_efforts_source: 'upstream' },
      ],
      test_models: [
        { id: 'opaque-member-x7', display_name: null, origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null },
      ],
    };
    const afterProbe: Source = {
      ...groupedSource,
      test_models: [
        { id: 'opaque-member-x7', display_name: null, origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null, retired: true },
      ],
    };
    vi.mocked(settlement.unread).mockResolvedValue(landing([afterProbe]));
    vi.spyOn(modelsApi, 'probeSource').mockResolvedValue(answer({ model_id: 'opaque-member-x7' }));
    const trackTarget: TrackSourceMutation = (work) => work(groupedSource, settlement);

    render(view(groupedSource, trackTarget));
    await userEvent.click(screen.getByRole('button', { name: 'Run test' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
  });
});
