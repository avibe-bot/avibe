import { ArrowRight, Check, HeartPulse, Smartphone } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router-dom';
import { Badge, type BadgeProps } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import type { HealthRequest, HealthViewState } from '@/lib/healthRequests';
import { getHealthConnection, healthRequestView } from '@/lib/healthRequests';
import type { DeviceChannelVersionStatus } from '@/lib/deviceLink';
import { hasNativeCapability } from '@/lib/native';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useDeviceChannelVersion } from '@/lib/useDeviceChannelVersion';
import { useHealthRequest } from './useHealthRequest';

const variants: Record<HealthViewState, BadgeProps['variant']> = {
  authorize: 'secondary', waiting: 'secondary', claimed: 'info', succeeded: 'success',
  connected: 'success', declined: 'secondary', failed: 'warning', expired: 'secondary',
  canceled: 'secondary', needsUpdate: 'warning',
};
type ViewProps = {
  state: HealthViewState;
  operation?: HealthRequest['operation'];
  metrics?: string[];
  minimumHealthVersion?: number;
  busy?: boolean;
  busyPhase?: 'pairing' | 'native' | 'unresponsive';
  retryable?: boolean;
  readOnly?: boolean;
  loadError?: boolean;
  onAuthorize?: () => void;
};

const legacyMetrics = ['steps', 'activity', 'workouts', 'sleep'];

function displayedMetrics(operation: HealthRequest['operation'], metrics: string[], minimumHealthVersion: number) {
  // The health:1 bridge cannot receive the new types in its native confirmation.
  // Keep expansion scope visible: its existing health:2 gate asks for an update.
  const legacyInitial = operation === 'health.connect' && minimumHealthVersion < 2
    && typeof window !== 'undefined' && window.avibeNative?.platform === 'ios'
    && hasNativeCapability('health', 1) && !hasNativeCapability('health', 2);
  return legacyInitial ? metrics.filter(metric => legacyMetrics.includes(metric)) : metrics;
}

/** ui/design: health/request-card — request metadata with the shell's supported consent scope. */
export function HealthRequestCardView({ state, operation = 'health.connect', metrics = legacyMetrics, minimumHealthVersion = 1, busy, busyPhase, retryable, readOnly, loadError, onAuthorize }: ViewProps) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-pink/15 text-pink-ink">
        <HeartPulse className="size-4" />
      </div>
      <div className="flex min-w-0 flex-1 basis-(--health-card-copy-basis) flex-col gap-0.5" aria-live="polite">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted">{t(operation === 'health.connect' ? 'health.title.connect' : 'health.title.refresh')}</span>
          {state !== 'authorize' && <Badge variant={variants[state]}>{t(`health.status.${state}`)}</Badge>}
        </div>
        <span className="text-health-metric font-semibold text-foreground">{displayedMetrics(operation, metrics, minimumHealthVersion).map(metric => t(`health.metric.${metric}`, { defaultValue: metric })).join(t('health.metricSeparator'))}</span>
        <span className="text-xs leading-5 text-muted">{t(state === 'needsUpdate' && operation === 'health.connect' && minimumHealthVersion >= 2 ? 'health.note.needsUpdateExpansion' : state === 'waiting' && operation === 'health.refresh' ? 'health.waitingRefresh' : `health.note.${state}`)}</span>
        {loadError && <span role="status" className="text-xs leading-5 text-muted">{t('health.loadError')}</span>}
        {busyPhase === 'unresponsive' && <span role="status" className="text-xs leading-5 text-muted">{t('health.reopenApp')}</span>}
      </div>
      {(state === 'authorize' || retryable) && <Button size="sm" className="shrink-0 max-sm:w-full" disabled={busy || loadError || readOnly} onClick={onAuthorize}>
        {t(busy ? (busyPhase === 'pairing' ? 'health.preparing' : 'health.connecting') : retryable ? 'health.retry' : 'health.authorize')}<ArrowRight className="size-3.5" />
      </Button>}
    </div>
  );
}

type TerminalHealthViewState = 'succeeded' | 'declined' | 'failed' | 'expired' | 'canceled' | 'needsUpdate';

function savedTerminalHealthView(request: HealthRequest): TerminalHealthViewState | null {
  if (request.state === 'queued' || request.state === 'claimed') return null;
  if (request.state === 'failed') {
    if (request.error?.code === 'user_declined') return 'declined';
    if (request.error?.code === 'capability_unavailable') return 'needsUpdate';
    return 'failed';
  }
  return request.state;
}

function LiveHealthRequestCard({ request, readOnly }: { request: HealthRequest; readOnly?: boolean }) {
  const live = useHealthRequest(request.id, request);
  return <HealthRequestCardView state={live.state ?? 'waiting'} operation={request.operation}
    readOnly={readOnly || !live.canAuthorize} metrics={live.request?.metrics ?? request.metrics} minimumHealthVersion={live.request?.minimum_health_version ?? request.minimum_health_version} busy={live.busy} busyPhase={live.busyPhase} retryable={live.retryable} loadError={live.loadError} onAuthorize={readOnly ? undefined : live.authorize} />;
}

/** ui/design: health/request-card/retired-zh — non-acting historical card after device-channel cutover. */
export function HealthRequestRetiredCardView({
  operation = 'health.connect',
  metrics = legacyMetrics,
  minimumHealthVersion = 1,
}: {
  operation?: HealthRequest['operation'];
  metrics?: string[];
  minimumHealthVersion?: number;
}) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-pink/15 text-pink-ink">
        <HeartPulse className="size-4" />
      </div>
      <div className="flex min-w-0 flex-1 basis-(--health-card-copy-basis) flex-col gap-0.5" aria-live="polite">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted">{t(operation === 'health.connect' ? 'health.title.connect' : 'health.title.refresh')}</span>
        </div>
        <span className="text-health-metric font-semibold text-foreground">{displayedMetrics(operation, metrics, minimumHealthVersion).map(metric => t(`health.metric.${metric}`, { defaultValue: metric })).join(t('health.metricSeparator'))}</span>
        <span className="text-xs leading-5 text-muted">{t('health.note.retired')}</span>
      </div>
    </div>
  );
}

/** Non-acting historical card shown on switched (`v1`) or indeterminate instances without starting live polling. */
function InertHealthRequestCard({ request, channelVersion }: {
  request: HealthRequest;
  channelVersion: Exclude<DeviceChannelVersionStatus, 'legacy' | 'pending'>;
}) {
  const { t } = useTranslation();
  const observedEntry = getHealthConnection().entries.get(request.id);
  const resolved = observedEntry?.kind === 'terminal' ? observedEntry.request : request;
  const savedTerminal = savedTerminalHealthView(resolved);
  if (!savedTerminal && channelVersion === 'v1') {
    return (
      <HealthRequestRetiredCardView
        operation={resolved.operation}
        metrics={resolved.metrics}
        minimumHealthVersion={resolved.minimum_health_version ?? 1}
      />
    );
  }
  const noteKey:
    | 'health.note.needsUpdateExpansion'
    | `health.note.${TerminalHealthViewState}`
    | 'health.loadError' = savedTerminal
    ? (savedTerminal === 'needsUpdate' && resolved.operation === 'health.connect' && (resolved.minimum_health_version ?? 1) >= 2
      ? 'health.note.needsUpdateExpansion'
      : `health.note.${savedTerminal}`)
    : 'health.loadError';
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-pink/15 text-pink-ink">
        <HeartPulse className="size-4" />
      </div>
      <div className="flex min-w-0 flex-1 basis-(--health-card-copy-basis) flex-col gap-0.5" aria-live="polite">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted">{t(resolved.operation === 'health.connect' ? 'health.title.connect' : 'health.title.refresh')}</span>
          {savedTerminal && <Badge variant={variants[savedTerminal]}>{t(`health.status.${savedTerminal}`)}</Badge>}
        </div>
        <span className="text-health-metric font-semibold text-foreground">{displayedMetrics(resolved.operation, resolved.metrics, resolved.minimum_health_version ?? 1).map(metric => t(`health.metric.${metric}`, { defaultValue: metric })).join(t('health.metricSeparator'))}</span>
        <span className="text-xs leading-5 text-muted">{t(noteKey)}</span>
      </div>
    </div>
  );
}

export function HealthRequestCard({ request, readOnly }: { request: HealthRequest; readOnly?: boolean }) {
  const routeActive = useRouteSurfaceActive();
  const channelVersion = useDeviceChannelVersion(routeActive);
  if (channelVersion === 'legacy') {
    return <LiveHealthRequestCard request={request} readOnly={readOnly} />;
  }
  if (channelVersion === 'pending') {
    // Match master's first frame while the version probe is in flight: read-only metadata view, no hook.
    return (
      <HealthRequestCardView
        state={healthRequestView(request)}
        operation={request.operation}
        metrics={request.metrics}
        minimumHealthVersion={request.minimum_health_version}
        readOnly
      />
    );
  }
  return <InertHealthRequestCard request={request} channelVersion={channelVersion} />;
}

/** ui/design: health/landing — a notification trampoline; no health values or settings. */
export function HealthLandingView({ state, operation = 'health.connect', metrics = legacyMetrics, minimumHealthVersion = 1, busy, busyPhase, retryable, readOnly, loadError, onAuthorize }: ViewProps) {
  const { t, i18n } = useTranslation();
  const language = i18n.resolvedLanguage ?? i18n.language;
  const metricList = new Intl.ListFormat(language, { type: 'conjunction' }).format(displayedMetrics(operation, metrics, minimumHealthVersion).map(metric => {
    const label = t(`health.metric.${metric}`, { defaultValue: metric });
    return language.startsWith('en') ? label.toLocaleLowerCase(language) : label;
  }));
  const connected = state === 'connected' || state === 'succeeded';
  const authorize = state === 'authorize';
  return (
    <div className="mx-auto flex min-h-(--health-landing-min-h) w-full max-w-(--health-landing-max-w) flex-col items-center justify-center px-5 py-10 text-center">
      <div className={cn('flex size-14 items-center justify-center rounded-2xl', connected ? 'bg-mint-soft text-mint-ink' : state === 'waiting' ? 'bg-cyan-soft text-cyan-ink' : 'bg-pink/15 text-pink-ink')}>
        {connected ? <Check className="size-7" /> : state === 'waiting' ? <Smartphone className="size-7" /> : <HeartPulse className="size-7" />}
      </div>
      <h1 className="mt-5 text-xl font-semibold leading-tight text-foreground">{t(authorize ? 'health.title.connect' : `health.status.${state}`)}</h1>
      <p className="mt-3 text-sm leading-6 text-muted" aria-live="polite">{t(authorize ? 'health.landing.authorize' : state === 'needsUpdate' && operation === 'health.connect' && minimumHealthVersion >= 2 ? 'health.note.needsUpdateExpansion' : state === 'waiting' && operation === 'health.refresh' ? 'health.waitingRefresh' : `health.note.${state}`,
        { metrics: metricList })}</p>
      {loadError && <p role="status" className="mt-3 text-sm text-muted">{t('health.loadError')}</p>}
      {busyPhase === 'unresponsive' && <p role="status" className="mt-3 text-sm text-muted">{t('health.reopenApp')}</p>}
      <div className="mt-7 flex w-full flex-col gap-2.5">
        {(authorize || retryable) && operation === 'health.connect' && <Button variant="brand" size="lg" className="w-full" disabled={busy || loadError || readOnly} onClick={onAuthorize}>{t(busy ? (busyPhase === 'pairing' ? 'health.preparing' : 'health.connecting') : retryable ? 'health.retry' : 'health.authorize')}</Button>}
        <Button asChild variant={authorize ? 'ghost' : 'outline'} size="lg" className="w-full"><Link to="/inbox">{t('health.landing.openConversations')}</Link></Button>
      </div>
      <p className="mt-5 text-xs leading-5 text-muted">{t('health.readOnly')}</p>
    </div>
  );
}

function HealthLandingRequest({ id }: { id: string }) {
  const live = useHealthRequest(id);
  const { t } = useTranslation();
  if (!live.request || !live.state) return <div className="mx-auto flex min-h-(--health-landing-min-h) max-w-(--health-landing-max-w) flex-col justify-center gap-5 px-5 text-center">
    <p role="status">{t(live.loadError ? 'health.loadError' : 'health.loading')}</p>
    <Button asChild variant="outline"><Link to="/inbox">{t('health.landing.openConversations')}</Link></Button>
  </div>;
  return <HealthLandingView {...live} readOnly={!live.canAuthorize} state={live.state} operation={live.request.operation} metrics={live.request.metrics} minimumHealthVersion={live.request.minimum_health_version} onAuthorize={live.authorize} />;
}

/** ui/design: health/landing/retired-zh — inert destination for old Health push URLs after cutover. */
export function HealthLandingRetiredView() {
  const { t } = useTranslation();
  return (
    <div className="mx-auto flex min-h-(--health-landing-min-h) w-full max-w-(--health-landing-max-w) flex-col items-center justify-center px-5 py-10 text-center">
      <div className="flex size-14 items-center justify-center rounded-2xl bg-pink/15 text-pink-ink">
        <HeartPulse className="size-7" />
      </div>
      <h1 className="mt-5 text-xl font-semibold leading-tight text-foreground">{t('health.landing.retiredTitle')}</h1>
      <p className="mt-3 text-sm leading-6 text-muted">{t('health.landing.retiredBody')}</p>
      <div className="mt-7 flex w-full flex-col gap-2.5">
        <Button asChild variant="outline" size="lg" className="w-full"><Link to="/inbox">{t('health.landing.openConversations')}</Link></Button>
      </div>
    </div>
  );
}

export default function HealthLandingPage() {
  const { requestId = '' } = useParams();
  const routeActive = useRouteSurfaceActive();
  const channelVersion = useDeviceChannelVersion(routeActive);
  const { t } = useTranslation();

  if (channelVersion === 'legacy') {
    return <HealthLandingRequest key={requestId} id={requestId} />;
  }
  if (channelVersion === 'v1') {
    return <HealthLandingRetiredView />;
  }
  return (
    <div className="mx-auto flex min-h-(--health-landing-min-h) max-w-(--health-landing-max-w) flex-col justify-center gap-5 px-5 text-center">
      <p role="status">{t(channelVersion === 'indeterminate' ? 'health.loadError' : 'health.loading')}</p>
      <Button asChild variant="outline"><Link to="/inbox">{t('health.landing.openConversations')}</Link></Button>
    </div>
  );
}
