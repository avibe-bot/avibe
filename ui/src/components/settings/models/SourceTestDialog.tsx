import * as React from 'react';
import type { TFunction } from 'i18next';
import { CheckCircle2, CircleX, FlaskConical, LoaderCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Combobox } from '@/components/ui/combobox';
import { CopyButton } from '@/components/ui/copy-button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogTitle } from '@/components/ui/dialog';
import type { TranslationKey } from '@/i18n/types';
import { cn } from '@/lib/utils';
import { Field } from './dialogFields';
import { apiFailure, modelsApi } from './modelsApi';
import { createContinuationSettlement, type TrackSourceMutation } from './mutationSettlement';
import { foldRegionRead } from './regionRead';
import { serverText } from './serverCopy';
import { classifySourceStatus } from './sourceStateClassification';
import { selectTestModel } from './testModelPreference';
import type { Source, SourceProbeProviderResponse, SourceProbeResult, SourceProbeStage, SuppliedModel } from './types';

type TestStatus =
  | { kind: 'result'; result: SourceProbeResult; stillBlocked: boolean }
  | { kind: 'unconfirmed'; providerResponse?: SourceProbeProviderResponse | null; fallbackError?: unknown }
  | null;

const UNREACHED_STAGE_KEY: Partial<Record<SourceProbeStage, TranslationKey>> = {
  network: 'settings.models.sourceTest.unreached.network',
  timeout: 'settings.models.sourceTest.unreached.timeout',
  credential: 'settings.models.sourceTest.unreached.credential',
  engine: 'settings.models.sourceTest.unreached.engine',
};

function isContinuationVerified(result: SourceProbeResult | null): boolean {
  return Boolean(
    result
    && result.reachable
    && result.protocol === 'openai_responses'
    && result.responses_continuation === 'ws_verified',
  );
}

function formatProviderResponse(response: SourceProbeProviderResponse, t: TFunction): string {
  const status = response.http_status !== null && response.http_status !== undefined
    ? String(response.http_status)
    : null;
  const errorType = response.error_type?.trim() || null;
  const errorMessage = response.error_message?.trim() || null;
  const replyExcerpt = response.reply_excerpt?.trim() || null;
  const localError = response.local_error?.trim() || null;

  if (!response.reached) {
    const lead = t(UNREACHED_STAGE_KEY[response.stage] ?? 'settings.models.sourceTest.unreached.generic') as string;
    return localError ? `${lead}\n${localError}` : lead;
  }

  const body = typeof response.body === 'string' && response.body.trim().length > 0
    ? response.body
    : null;
  if (body !== null) {
    return status ? `${status}\n${body}` : body;
  }

  if (response.stage === 'success' && !errorType && !errorMessage) {
    if (status && replyExcerpt) return `${status} · ${replyExcerpt}`;
    if (status) return localError ? `${status} · ${localError}` : status;
    if (replyExcerpt) return replyExcerpt;
    return localError ?? (t('settings.models.sourceTest.unreached.generic') as string);
  }

  const head = [status, errorType].filter(Boolean).join(' ');
  const detail = errorMessage ?? localError;
  if (head && detail) return `${head} · ${detail}`;
  if (head) return head;
  if (detail) return detail;
  return t('settings.models.sourceTest.unreached.generic') as string;
}

function formatUnconfirmedFallback(error: unknown, t: TFunction): string | null {
  if (error === undefined || error === null) return null;
  const lead = t('settings.models.sourceTest.unreached.generic') as string;
  const failure = apiFailure(error);
  if (failure) {
    const statusPart = failure.responseStatus !== undefined ? `HTTP ${failure.responseStatus}` : null;
    const rawCode = failure.code?.trim() || null;
    const redundantHttpCode = failure.responseStatus !== undefined && rawCode === `http_${failure.responseStatus}`;
    const codePart = redundantHttpCode ? null : rawCode;
    const rawDetail = failure.detail?.trim() || null;
    const detailPart = rawDetail && rawDetail !== codePart ? rawDetail : null;
    const summary = [statusPart, codePart, detailPart].filter(Boolean).join(' · ');
    return summary ? `${lead}\n${summary}` : lead;
  }
  if (error instanceof Error) {
    const message = error.message.trim();
    return message ? `${lead}\n${message}` : lead;
  }
  if (typeof error === 'string' && error.trim()) {
    return `${lead}\n${error.trim()}`;
  }
  return lead;
}

/** Explicit raw transport rows eligible for Source probing. Falls back to
 *  `source.models` only when `test_models` is absent; an explicit empty array
 *  means no transport test targets exist. */
const sourceTestModels = (source: Source): readonly SuppliedModel[] => (
  Array.isArray(source.test_models) ? source.test_models : source.models
);

async function executeSourceProbe(
  trackMutation: TrackSourceMutation,
  selected: string,
): Promise<Exclude<TestStatus, null>> {
  let resultStatus: Exclude<TestStatus, null> = { kind: 'unconfirmed' };
  try {
    await trackMutation(async (latest, settlement) => {
      let answer: SourceProbeResult;
      try {
        answer = await modelsApi.probeSource(latest.id, selected);
      } catch (error) {
        const failure = apiFailure(error);
        const providerResponse = failure?.providerResponse ?? null;
        const fallbackError = providerResponse ? undefined : error;
        try {
          if (failure?.code === 'source_not_found') await settlement.gone(latest.id);
          else await settlement.unread();
        } catch {
          // Keep the probe failure's own diagnostics even if post-failure reconciliation throws.
        }
        resultStatus = { kind: 'unconfirmed', providerResponse, fallbackError };
        return;
      }
      const providerResponse = answer.provider_response ?? null;
      // Reconciliation, not an old dialog snapshot, owns the current identity.
      // A read this dialog cannot complete leaves the probe unconfirmed rather
      // than retrying the same read here.
      let landing: Awaited<ReturnType<typeof settlement.unread>>;
      try {
        landing = await settlement.unread();
      } catch (error) {
        resultStatus = {
          kind: 'unconfirmed',
          providerResponse,
          fallbackError: providerResponse ? undefined : error,
        };
        return;
      }
      const current = landing === null ? undefined : foldRegionRead<Source[], Source | undefined>(landing.sources, {
        loading: () => undefined,
        ready: (sources) => sources.find((item) => item.id === latest.id),
        unread: () => undefined,
        degraded: () => undefined,
      });
      const matches = current && current.credential_ref === latest.credential_ref
        && current.base_url === latest.base_url && current.protocol === latest.protocol
        // Every credential change mints a new generation, which verification keeps.
        && (current.credential_generation ?? null) === (latest.credential_generation ?? null)
        && sourceTestModels(current).some((model) => model.id === selected && !model.retired);
      // Only a verified reply clears a Source-wide block, so the reconciled
      // state, not `reachable`, says whether the provider is available.
      resultStatus = matches
        ? { kind: 'result', result: answer, stillBlocked: classifySourceStatus(current.state.status) !== null }
        : { kind: 'unconfirmed', providerResponse };
    });
  } catch (error) {
    resultStatus = { kind: 'unconfirmed', fallbackError: error };
  }
  return resultStatus;
}

export const SourceTestDialog: React.FC<{
  source: Source;
  onClose: () => void;
  trackMutation: TrackSourceMutation;
}> = ({ source, onClose, trackMutation }) => {
  const { t } = useTranslation();
  const testModels = sourceTestModels(source);
  const [selection, setSelection] = React.useState(() => selectTestModel(testModels));
  const [busy, setBusy] = React.useState(false);
  const [status, setStatus] = React.useState<TestStatus>(null);
  const [expandedFor, setExpandedFor] = React.useState<TestStatus>(null);
  const [overflowFor, setOverflowFor] = React.useState<{ status: TestStatus; overflowing: boolean } | null>(null);
  const responseBoxRef = React.useRef<HTMLPreElement>(null);
  const [continuation] = React.useState(createContinuationSettlement);
  const running = React.useRef(false);
  // Every credential change, a same-handle reauthentication included, mints a new generation that verification keeps.
  const identity = `${source.id}/${source.credential_ref}/${source.credential_generation ?? ''}/${source.base_url}/${source.protocol}`;
  const selected = selectTestModel(testModels, selection);
  React.useEffect(() => {
    continuation.invalidate();
    setStatus(null);
    return () => { continuation.invalidate(); };
  }, [continuation, identity, selected]);
  const options = testModels.filter((model) => !model.retired).map((model) => ({
    value: model.id, label: model.id,
  }));
  const run = async () => {
    if (!selected || running.current) return;
    running.current = true;
    setBusy(true);
    setStatus(null);
    const ticket = continuation.begin();
    try {
      const nextStatus = await executeSourceProbe(trackMutation, selected);
      continuation.settle(ticket, () => setStatus(nextStatus));
    } finally {
      running.current = false;
      setBusy(false);
    }
  };
  const result = status?.kind === 'result' ? status.result : null;
  const stillBlocked = status?.kind === 'result' && status.stillBlocked;
  const continuationVerified = isContinuationVerified(result);
  const providerResponse = status?.kind === 'result'
    ? status.result.provider_response ?? null
    : status?.kind === 'unconfirmed'
      ? status.providerResponse ?? null
      : null;
  const providerResponseText = providerResponse
    ? formatProviderResponse(providerResponse, t)
    : status?.kind === 'unconfirmed'
      ? formatUnconfirmedFallback(status.fallbackError, t)
      : null;
  const expanded = status !== null && expandedFor === status;
  React.useLayoutEffect(() => {
    const node = responseBoxRef.current;
    if (!node || expanded || status === null || providerResponseText === null) return undefined;
    const currentStatus = status;
    const measure = () => {
      const overflowing = node.scrollHeight > node.clientHeight + 1;
      setOverflowFor((prev) => (
        prev?.status === currentStatus && prev.overflowing === overflowing
          ? prev
          : { status: currentStatus, overflowing }
      ));
    };
    const frame = typeof requestAnimationFrame === 'function' ? requestAnimationFrame(measure) : null;
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(measure) : null;
    observer?.observe(node);
    return () => {
      if (frame !== null && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(frame);
      observer?.disconnect();
    };
  }, [expanded, providerResponseText, status]);
  const isOverflowing = status !== null && overflowFor?.status === status && overflowFor.overflowing;
  const canToggleExpand = providerResponseText !== null && (expanded || isOverflowing);
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent closeLabel={t('common.close')}>
        <DialogTitle className="min-w-0 break-words pr-6">{t('settings.models.sourceTest.title', { source: source.display_name })}</DialogTitle>
        <DialogDescription>
          {/* ui/design: models/source-detail/hub-subscription-test */}
          {t(source.kind === 'subscription' ? 'settings.models.sourceTest.subscriptionHint' : 'settings.models.sourceTest.hint')}
          {classifySourceStatus(source.state.status) !== null && ` ${t('settings.models.sourceTest.cooldownHint')}`}
        </DialogDescription>
        <Field label={t('settings.models.sourceTest.model')}>
          {(id) => <Combobox id={id} ariaLabel={t('settings.models.sourceTest.model')} options={options}
            value={selected} disabled={busy || options.length === 0} allowCustomValue={false}
            onValueChange={(value) => { setSelection(value); setStatus(null); }} />}
        </Field>
        {options.length === 0 && <p className="text-sm text-muted">{t('settings.models.sourceTest.empty')}</p>}
        {status && <div className="flex min-w-0 flex-col gap-2">
          {result && (
            <div className="flex min-w-0 flex-col gap-1">
              <p role="status" className={cn('min-w-0 break-words text-sm', result.reachable ? 'model-hub-ink-mint' : 'text-destructive-ink')}>
                {result.reachable ? <CheckCircle2 aria-hidden className="mr-1.5 inline size-4 align-[-3px]" /> : <CircleX aria-hidden className="mr-1.5 inline size-4 align-[-3px]" />}
                {result.reachable
                  ? t('settings.models.sourceTest.success', { model: result.model_id, ms: result.latency_ms })
                  : t('settings.models.sourceTest.failure', {
                    model: result.model_id,
                    reason: serverText(t, result.error, 'settings.models.sourceTest.unknown'),
                  })}
                {result.reachable && stillBlocked && ` ${t('settings.models.sourceTest.stillUnavailable')}`}
              </p>
              {continuationVerified && (
                /* ui/design: models/source-detail/test-continuation-ws-verified */
                <p
                  data-responses-continuation="ws_verified"
                  className="min-w-0 break-words text-xs leading-snug text-muted"
                >
                  {t('settings.models.sourceTest.continuation.verified')}
                </p>
              )}
            </div>
          )}
          {status.kind === 'unconfirmed' && <p role="alert" className="text-sm text-destructive-ink">{t('settings.models.sourceTest.requestFailed')}</p>}
          {providerResponseText !== null && (
            /* ui/design: models/source-detail/test-response-failed */
            <div className="flex min-w-0 flex-col gap-1.5 pt-0.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-1.5">
                  <span className="text-[11.5px] font-semibold text-muted">{t('settings.models.sourceTest.providerResponse')}</span>
                  {providerResponse?.truncated && (
                    <span
                      data-provider-response-truncated
                      className="rounded border border-border bg-background/70 px-1.5 py-0.5 text-[10.5px] font-medium leading-none text-muted"
                    >
                      {t('settings.models.sourceTest.truncated')}
                    </span>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  {canToggleExpand && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="2xs"
                      aria-expanded={expanded}
                      onClick={() => setExpandedFor(expanded ? null : status)}
                    >
                      {t(expanded ? 'settings.models.sourceTest.collapse' : 'settings.models.sourceTest.expand')}
                    </Button>
                  )}
                  <CopyButton value={providerResponseText} variant="ghost" size="2xs" className="shrink-0" />
                </div>
              </div>
              <pre
                ref={responseBoxRef}
                data-provider-response
                data-expanded={expanded ? 'true' : 'false'}
                className={cn(
                  'min-w-0 whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-lg border border-border bg-background/70 px-3 py-2 font-mono text-[11.5px] leading-relaxed text-foreground',
                  expanded ? 'overflow-visible' : 'max-h-44 overflow-y-auto',
                )}
              >
                {providerResponseText}
              </pre>
            </div>
          )}
        </div>}
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{t('common.close')}</Button>
          <Button disabled={busy || !selected} onClick={() => void run()}>
            {busy ? <LoaderCircle className="size-4 animate-spin" /> : <FlaskConical className="size-4" />}
            {t(busy ? 'settings.models.sourceTest.running' : 'settings.models.sourceTest.run')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
