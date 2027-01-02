// The "what actually happened upstream" half of a backend-failure notice.
//
// The notice itself is one sentence of Avibe copy; this reads the Turn's Model
// Hub provenance record (the notice's `turn_id` is the record's key) and lays
// out every attempt the gateway made: which source, which model, the upstream
// HTTP status and machine error code, and why it moved on. That is what lets a
// user see the refusal came from the upstream API and not from the gateway.
//
// The upstream message is kept only as the engine client's credential-redacted,
// 400-character projection. A failure the agent backend reported on its own is
// labeled as the backend's diagnostic, never as an upstream answer. Local OS
// reasons are also carried by the notice, so details survive an unavailable
// provenance read.
import * as React from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { isBackendFailureNotice, isRetryableFailureNotice } from '../../lib/chatMessageTypes';
import type { TurnProvenance } from '../settings/models/types';
import { ApiCallError } from '../settings/models/modelsApi';
import { CopyButton } from '../ui/copy-button';
import { readNames, readRecord } from './failureDetailsReads';

type Row = {
  key: string;
  source: string;
  model: string | null;
  status: number | null;
  code: string | null;
  // The agent backend's typed failure kind, for a failure it reported itself.
  kind: string | null;
  reason: string;
  detail: string | null;
  // Who said `detail`: a network attempt's text is the connection failure and
  // a backend-reported failure's is the backend's, neither an upstream answer.
  said: 'upstream' | 'connection' | 'backend';
};

const DETAIL_LABEL = {
  upstream: 'chat.failureDetails.upstreamDetail',
  connection: 'chat.failureDetails.connectionDetail',
  backend: 'chat.failureDetails.backendDetail',
} as const satisfies Record<Row['said'], string>;

const RECORD_RETRIES = 3;
const RECORD_RETRY_MS = 1_000;

type Detail = { record: TurnProvenance; names: Record<string, string> };

// Drawn as the notice bubble's second line. The record is read up front, and
// a turn with neither a readable record nor a local diagnostic offers no toggle.
export function FailureDetails({ message, said }: { message: WorkbenchMessage; /** The notice's sentence as the page draws it. */ said: string }) {
  const { t } = useTranslation();
  const [open, setOpen] = React.useState(false);
  const [detail, setDetail] = React.useState<Detail | null>(null);
  // The record names Sources and routes, so it is Model Hub management data:
  // a chat-only role gets the notice and its retry, not a read bound to fail.
  const { capabilities } = useInstanceAuthorization();
  const eligible = capabilities.can_manage_instance && isBackendFailureNotice(message);
  // A cross-Session replay may display its snapshot but cannot read another
  // Session's Turn record or acquire Retry eligibility.
  const turnId = isRetryableFailureNotice(message) ? message.metadata!.turn_id as string : '';
  const localErrorDetail = (
    typeof message.metadata?.local_error_detail === 'string' ? message.metadata.local_error_detail : ''
  ).trim() || detail?.record.terminal_error?.local_error_detail;

  React.useEffect(() => {
    if (!eligible || !turnId) return;
    let active = true;
    let retry: ReturnType<typeof setTimeout> | undefined;
    setDetail(null);
    const load = async (attempt: number) => {
      try {
        const record = await readRecord(turnId);
        // Names are a courtesy: a role that cannot read Sources, or a source
        // deleted since, still gets the stable id.
        const names = await readNames();
        if (active) setDetail({ record, names });
      } catch (error) {
        // A live notice can arrive before its Turn is settled; the record
        // appears moments later. Anything else to show is shown as nothing.
        if (active && error instanceof ApiCallError && error.code === 'turn_not_found' && attempt < RECORD_RETRIES) {
          retry = setTimeout(() => { void load(attempt + 1); }, RECORD_RETRY_MS * 2 ** attempt);
        }
      }
    };
    void load(0);
    return () => {
      active = false;
      clearTimeout(retry);
    };
  }, [eligible, turnId]);

  if (!eligible || (!detail && !localErrorDetail)) return null;

  // Blockers carry the event-reason vocabulary (`cooldown`, `credential_expired`,
  // …); only a source detail arrives as a full i18n key.
  const blockerLabel = (reason: string): string => {
    if (reason === 'native_cli_unavailable') return t('models.probe.native_cli_unavailable');
    if (reason.includes('.')) return t(reason, { defaultValue: reason });
    return t(`chat.failureDetails.reason.${reason}`, { defaultValue: reason });
  };

  const rows = (record: TurnProvenance, names: Record<string, string>): Row[] => {
    const name = (id: string | null) => (id ? names[id] ?? id : '—');
    const attempts: Row[] = record.failed_attempts.map((entry, index) => ({
      key: `attempt:${index}`,
      source: name(entry.source_id),
      model: entry.configured_model_id,
      status: entry.http_status ?? null,
      code: null,
      kind: null,
      reason: t(`chat.failureDetails.reason.${entry.reason}`, { defaultValue: entry.reason }),
      detail: entry.upstream_detail ?? null,
      said: entry.reason === 'network' ? 'connection' : 'upstream',
    }));
    const terminal = record.terminal_error;
    if (terminal) {
      const backend = terminal.reason === 'backend_error';
      attempts.push({
        key: 'terminal',
        source: name(terminal.source_id),
        model: terminal.configured_model_id,
        status: backend ? null : terminal.http_status ?? null,
        code: backend ? null : terminal.upstream_error_code ?? null,
        kind: terminal.error_kind ?? null,
        reason: t(`settings.models.routing.errorReason.${terminal.reason}`),
        detail: (backend ? terminal.backend_error_detail : terminal.upstream_detail) ?? null,
        said: backend ? 'backend' : 'upstream',
      });
    }
    return attempts;
  };

  // What he hands on says first why the Turn failed, in the words that stand on the page. The record knows only the
  // calls to the model: one that was answered says `served`, also where the Turn died of something else afterwards.
  const copied = (record?: TurnProvenance): string => JSON.stringify({
    error: said.trim(),
    ...(localErrorDetail ? { error_detail: localErrorDetail } : {}),
    ...(turnId ? { turn_id: turnId } : {}),
    ...(record ? { model_calls: record } : {}),
  }, null, 2);
  const copyButton = (record?: TurnProvenance) => <CopyButton value={copied(record)} label={t('chat.failureDetails.copyRecord') as string} />;

  const body = (() => {
    if (!detail) return null;
    const { record, names } = detail;
    const attempts = rows(record, names);
    // A terminal failure is an upstream refusal only when the upstream refused
    // the parameters; an engine, protocol or tool failure is Avibe's side.
    const outcome = record.outcome === 'failed_terminal' && record.terminal_error?.reason !== 'invalid_parameter'
      ? 'failed_local'
      : record.outcome;
    const upstreamFacts = attempts.some(
      (row) => row.status !== null || row.code !== null || (row.detail !== null && row.said === 'upstream'),
    );
    return (
      <div className="flex flex-col gap-2">
        <p className="text-gold-ink">
          {t(`chat.failureDetails.outcome.${outcome}`, { model: record.requested_model_id })}
        </p>
        {attempts.length > 0 && (
          <ol className="flex flex-col gap-1.5">
            {attempts.map((row) => (
              <li key={row.key} className="flex flex-col gap-0.5 rounded-md border border-gold/25 bg-gold/[0.06] px-2.5 py-1.5">
                <span className="font-mono text-gold-ink">{row.source} · {row.model ?? '—'}</span>
                <span className="flex flex-wrap gap-x-3 gap-y-0.5 text-gold-ink/70">
                  <span>{t('chat.failureDetails.httpStatus')}: <span className="font-mono text-gold-ink">{row.status ?? '—'}</span></span>
                  {row.code && <span>{t('chat.failureDetails.errorCode')}: <span className="font-mono text-gold-ink">{row.code}</span></span>}
                  {row.kind && <span>{t('chat.failureDetails.errorKind')}: <span className="text-gold-ink">{t(`settings.models.routing.errorKind.${row.kind}`, { defaultValue: row.kind })}</span></span>}
                  <span>{t('chat.failureDetails.reasonLabel')}: <span className="text-gold-ink">{row.reason}</span></span>
                </span>
                {row.detail && (
                  <span className="text-gold-ink/70">
                    {t(DETAIL_LABEL[row.said])}:{' '}
                    <span className="whitespace-pre-wrap break-words font-mono text-gold-ink">{row.detail}</span>
                  </span>
                )}
              </li>
            ))}
          </ol>
        )}
        {record.blockers.length > 0 && (
          <div className="flex flex-col gap-1">
            <span className="text-gold-ink/70">{t('chat.failureDetails.blockers')}</span>
            <ul className="flex flex-col gap-0.5">
              {record.blockers.map((blocker, index) => (
                <li key={index} className="font-mono text-gold-ink">
                  {names[blocker.source_id] ?? blocker.source_id} · {blocker.model_id}
                  <span className="font-sans text-gold-ink/70"> — {blockerLabel(blocker.reason)}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
        {upstreamFacts && <p className="text-gold-ink/70">{t('chat.failureDetails.upstreamNote')}</p>}
        <span className="flex min-w-0 flex-col items-start gap-2 text-gold-ink/70">
          <span className="max-w-full break-all font-mono">{record.turn_id}</span>
          {copyButton(record)}
        </span>
      </div>
    );
  })();

  return (
    <>
      <button
        type="button"
        className="mt-0.5 inline-flex items-center gap-0.5 self-start rounded text-[12px] text-gold-ink/80 hover:text-gold-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        {open ? <ChevronDown className="size-3" aria-hidden /> : <ChevronRight className="size-3" aria-hidden />}
        {t(open ? 'chat.failureDetails.hide' : 'chat.failureDetails.show')}
      </button>
      {open && (
        <div className="mt-1.5 flex min-w-0 flex-col gap-2 text-[12px] leading-relaxed">
          {localErrorDetail && (
            <div className="flex min-w-0 flex-col gap-1">
              <span className="text-gold-ink/70">{t('chat.failureDetails.localError')}</span>
              <pre className="whitespace-pre-wrap break-words font-mono text-gold-ink">{localErrorDetail}</pre>
            </div>
          )}
          {/* A fault of the store can take the record with it: what is known here is still his to hand on. */}
          {body ?? <span className="self-start">{copyButton()}</span>}
        </div>
      )}
    </>
  );
}
