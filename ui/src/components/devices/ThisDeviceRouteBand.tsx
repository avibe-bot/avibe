// 「本设备」 route + in-place speed-test band on the Devices page
// (ui/design: settings/devices-route/*; owner approved 2026-12-14: desktop variant C,
// phone flat band). Props only; DevicesPage owns live path reads and the single-shot
// speed test (`direct.measure`).
import type { ReactNode } from 'react';
import clsx from 'clsx';
import type { TFunction } from 'i18next';
import { Cloud, LoaderCircle, Monitor, RefreshCw, Smartphone } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { TranslationKey } from '@/i18n/types';
import type { MeasureLeg } from '@/lib/nativeDirectMeasure';
import { measureLegMatchesUsing } from '@/lib/remoteAccessDirect';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { joinParts, timeParts } from './format';
import { IconTile } from './parts';
import type { DeviceDirectPath, PathKind, ThisDeviceMeasure, ThisDeviceRoute } from './types';

type LegTiming = { median: number; max: number; ok: number; samples: number };
type LegDisplay =
  | { kind: 'ok'; timing: LegTiming }
  | { kind: 'error'; reason: 'timeout' | 'failed' };

const ROUTE_NAME: Record<PathKind, TranslationKey> = {
  lan: 'remoteAccess.direct.usingLan',
  punched: 'remoteAccess.direct.usingPunched',
  direct: 'remoteAccess.direct.usingDirect',
  relay: 'remoteAccess.direct.usingRelay',
  tunnel: 'remoteAccess.direct.usingTunnel',
};

/** Route colours: direct is mint, the relay violet, the tunnel cyan. */
const TONE: Record<PathKind, { dot: string; ink: string; bar: string; glow: string }> = {
  lan: { dot: 'bg-mint', ink: 'text-mint-ink', bar: 'bg-mint', glow: 'shadow-glow-dot-mint' },
  punched: { dot: 'bg-mint', ink: 'text-mint-ink', bar: 'bg-mint', glow: 'shadow-glow-dot-mint' },
  direct: { dot: 'bg-mint', ink: 'text-mint-ink', bar: 'bg-mint', glow: 'shadow-glow-dot-mint' },
  relay: { dot: 'bg-violet', ink: 'text-violet-ink', bar: 'bg-violet/80', glow: 'shadow-glow-sm-violet' },
  tunnel: { dot: 'bg-cyan', ink: 'text-cyan-ink', bar: 'bg-cyan/60', glow: 'shadow-glow-sm-cyan' },
};

const AT_KEYS = {
  today: 'devices.connection.measure.atToday',
  yesterday: 'devices.connection.measure.atYesterday',
  other: 'devices.connection.measure.atDated',
} as const satisfies Record<NonNullable<ReturnType<typeof timeParts>>['day'], TranslationKey>;

const bandTint = (kind: PathKind) => (
  kind === 'tunnel' ? 'bg-cyan-soft/25' : kind === 'relay' ? 'bg-violet-soft/25' : 'bg-mint-soft/35'
);

function parseLeg(leg: MeasureLeg | null | undefined, samples: number): LegDisplay {
  if (!leg) return { kind: 'error', reason: 'failed' };
  if (leg.ok > 0 && leg.medianMs !== null && leg.maxMs !== null) {
    return {
      kind: 'ok',
      timing: {
        median: Math.round(leg.medianMs),
        max: Math.round(leg.maxMs),
        ok: leg.ok,
        samples,
      },
    };
  }
  return { kind: 'error', reason: leg.error === 'timeout' ? 'timeout' : 'failed' };
}

function legSublineText(t: TFunction, display: LegDisplay | null): string | null {
  if (!display) return null;
  if (display.kind === 'error') {
    return t(display.reason === 'timeout' ? 'devices.connection.measure.timedOut' : 'devices.connection.measure.failed');
  }
  const { timing } = display;
  const value = t('devices.connection.measure.value', {
    median: t('remoteAccess.direct.legMs', { ms: timing.median }),
    max: t('remoteAccess.direct.legMs', { ms: timing.max }),
  });
  return timing.ok < timing.samples
    ? t('devices.connection.measure.partial', { value, ok: timing.ok, samples: timing.samples })
    : value;
}

function appDirectNoteText(t: TFunction, appDirect: DeviceDirectPath): string | null {
  // Both agreed templates carry `{{ms}}`; wait until the App reports a live round trip so we
  // never render dangling punctuation or empty parentheses.
  if (appDirect.rttMs === null) return null;
  const ms = t('remoteAccess.direct.legMs', { ms: appDirect.rttMs });
  if (appDirect.kind === 'relay') {
    return t('devices.reach.appRelayPageTunnel', { ms });
  }
  return t('devices.reach.appDirectPageTunnel', { path: t(ROUTE_NAME[appDirect.kind]), ms });
}

function PhoneRow({ kind, family, figure, failed, timing, subline, scale, reserveBar, reserveSubline, inUse, action }: {
  kind: PathKind;
  family?: 'ipv4' | 'ipv6';
  /** The big number at the right: the measured median, or the App's live round trip. */
  figure?: number;
  /** This route's speed test leg failed: show 「没能测」 where the figure is and keep an empty bar track. */
  failed?: boolean;
  timing?: LegTiming;
  subline?: string | null;
  /** The slower median (or this leg's own median when the other failed), for the bar's length. */
  scale?: number;
  /** Keep the bar track height reserved while measuring or when this leg failed. */
  reserveBar?: boolean;
  /** Keep one subline height reserved while the initial measurement runs. */
  reserveSubline?: boolean;
  inUse?: boolean;
  action?: ReactNode;
}) {
  const { t } = useTranslation();
  const tone = TONE[kind];
  const showBar = (scale !== undefined && Boolean(timing)) || Boolean(reserveBar);
  const showSubline = Boolean(subline) || Boolean(reserveSubline);
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex min-h-[26px] items-center gap-2.5">
        <span aria-hidden className={clsx('size-2.5 shrink-0 rounded-full', tone.dot, inUse && tone.glow, !inUse && 'opacity-60')} />
        <span className={clsx('truncate text-[15px] font-semibold', inUse ? tone.ink : 'text-foreground/80')}>{t(ROUTE_NAME[kind])}</span>
        {family && <span className="shrink-0 text-[12px] text-muted">{t(family === 'ipv4' ? 'remoteAccess.direct.familyIpv4' : 'remoteAccess.direct.familyIpv6')}</span>}
        {inUse && <Badge variant="success" className="shrink-0 px-1.5 py-0 text-2xs">{t('devices.connection.inUse')}</Badge>}
        <span className="ml-auto shrink-0">
          {action ?? (failed ? (
            <span className="text-[13px] font-medium text-muted">{t('devices.reach.notMeasured')}</span>
          ) : figure !== undefined && (
            <span className={clsx('text-[17px] font-bold tabular-nums', inUse ? 'text-foreground' : 'text-foreground/75')}>
              {t('remoteAccess.direct.legMs', { ms: figure })}
            </span>
          ))}
        </span>
      </div>
      {showBar && (
        <div aria-hidden className="ml-5 h-1.5 overflow-hidden rounded-full bg-field">
          {scale !== undefined && timing && (
            <span className={clsx('block h-full rounded-full', tone.bar, inUse && tone.glow)} style={{ width: `${Math.max(3, (timing.median / scale) * 100)}%` }} />
          )}
        </div>
      )}
      {showSubline && (
        <span
          aria-hidden={!subline || undefined}
          className="ml-5 block min-h-[17px] text-[11.5px] leading-[17px] tabular-nums text-muted"
        >
          {subline}
        </span>
      )}
    </div>
  );
}

function DesktopRouteName({ kind, family, inUse }: { kind: PathKind; family?: 'ipv4' | 'ipv6'; inUse?: boolean }) {
  const { t } = useTranslation();
  const tone = TONE[kind];
  return (
    <span className="flex min-w-0 items-center gap-2">
      <span aria-hidden className={clsx('size-2 shrink-0 rounded-full', tone.dot, inUse ? tone.glow : 'opacity-60')} />
      <span className={clsx('truncate text-[14px] font-semibold', inUse ? tone.ink : 'text-foreground/80')}>{t(ROUTE_NAME[kind])}</span>
      {family && <span className="shrink-0 text-[11.5px] text-muted">{t(family === 'ipv4' ? 'remoteAccess.direct.familyIpv4' : 'remoteAccess.direct.familyIpv6')}</span>}
      {inUse && <Badge variant="success" className="shrink-0 px-1.5 py-0 text-2xs">{t('devices.connection.inUse')}</Badge>}
    </span>
  );
}

function DesktopFigure({ ms, failed, inUse }: { ms?: number; failed?: boolean; inUse?: boolean }) {
  const { t } = useTranslation();
  if (failed) return <span className="text-[12.5px] font-medium text-muted">{t('devices.reach.notMeasured')}</span>;
  if (ms === undefined) return null;
  return <span className={clsx('text-[16px] font-bold tabular-nums', inUse ? 'text-foreground' : 'text-foreground/75')}>{t('remoteAccess.direct.legMs', { ms })}</span>;
}

function DesktopBar({ kind, timing, scale, inUse }: { kind: PathKind; timing?: LegTiming; scale?: number; inUse?: boolean }) {
  if (!timing || scale === undefined) return null;
  const tone = TONE[kind];
  return (
    <span aria-hidden className="block h-1.5 w-full overflow-hidden rounded-full bg-field">
      <span className={clsx('block h-full rounded-full', tone.bar, inUse && tone.glow)} style={{ width: `${Math.max(2, (timing.median / scale) * 100)}%` }} />
    </span>
  );
}

/**
 * Reserves the exact band shape inside a native shell (`direct` >= 3) while `pageVia` or
 * `direct.status()` has not arrived yet (or briefly drops to null during a hand-over), so the
 * page never flashes the plain-browser layout or shifts down when the route arrives. No spinner.
 */
export function ThisDeviceRouteSkeleton({
  selfKind = 'desktop',
  standalone = false,
}: {
  selfKind?: 'desktop' | 'phone';
  standalone?: boolean;
}) {
  const { t } = useTranslation();
  const SelfIcon = selfKind === 'phone' ? Smartphone : Monitor;
  return (
    <>
      <section
        data-testid="this-device-route-skeleton-phone"
        aria-busy="true"
        className={clsx('flex flex-col gap-3 bg-field/40 px-5 py-3.5 md:hidden', !standalone && 'border-t border-border')}
      >
        <div className="flex min-h-7 items-center justify-between gap-3">
          <span className="text-[12px] font-semibold tracking-wide text-foreground/70">{t('devices.list.thisDevice')}</span>
        </div>
        {[0, 1].map((row) => (
          <div key={row} aria-hidden className="flex flex-col gap-1.5">
            <div className="flex min-h-[26px] items-center gap-2.5">
              <span className="size-2.5 shrink-0 rounded-full bg-field" />
              <span className="h-4 w-28 rounded bg-field" />
              <span className="ml-auto h-5 w-12 rounded bg-field" />
            </div>
            <div className="ml-5 h-1.5 rounded-full bg-field" />
            <span className="ml-5 flex h-[17px] items-center">
              <span className="h-3 w-32 rounded bg-field/80" />
            </span>
          </div>
        ))}
      </section>

      <div
        data-testid="this-device-route-skeleton-desktop"
        aria-busy="true"
        className={clsx('hidden bg-field/40 md:block', !standalone && 'border-t border-border')}
      >
        {[0, 1].map((row) => (
          <div key={row} aria-hidden className={clsx('flex items-center gap-3.5 px-5 py-3', row > 0 && 'border-t border-border/60')}>
            <IconTile>{row === 0 ? <SelfIcon size={18} /> : <Cloud size={18} />}</IconTile>
            <div className="flex w-[260px] shrink-0 flex-col gap-0.5">
              <span className="flex h-[21px] items-center">
                <span className="h-3.5 w-32 rounded bg-field" />
              </span>
              <span className="ml-4 flex h-[17px] items-center">
                <span className="h-3 w-40 rounded bg-field/80" />
              </span>
            </div>
            <span className="min-w-0 flex-1">
              <span className="block h-1.5 w-full rounded-full bg-field" />
            </span>
            <span className="w-[72px] shrink-0 text-right">
              <span className="ml-auto block h-5 w-12 rounded bg-field" />
            </span>
            <span className="flex w-7 shrink-0 justify-end" />
          </div>
        ))}
      </div>
    </>
  );
}

export function ThisDeviceRouteBand({
  route,
  measure,
  selfKind = 'desktop',
  standalone = false,
  onMeasure,
}: {
  route: ThisDeviceRoute;
  measure?: ThisDeviceMeasure;
  selfKind?: 'desktop' | 'phone';
  /** Rendered as the first child of its own SettingsPanel (member without ReachCard): omit border-t. */
  standalone?: boolean;
  onMeasure?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const { using, appDirect } = route;
  const kind: PathKind = using.kind;
  const onTunnel = kind === 'tunnel';
  const family = 'family' in using ? using.family : undefined;
  const liveMs = 'rttMs' in using && using.rttMs !== null ? using.rttMs : undefined;

  const canMeasure = Boolean(measure?.available);
  const running = Boolean(measure?.running);
  const result = measure?.result ?? null;
  // When a measurement exists, keep its tunnel leg and ↻ timestamp even if the live route has
  // since switched: a mismatched non-null `current` leg is ignored for the active route row (so
  // stale LAN timings never appear under Relay/IPv6), while `current: null` on a live direct/relay
  // route or a `null` tunnel leg maps to a failed leg (「没能测」).
  const routeDisplay: LegDisplay | null = !onTunnel && result
    ? (result.current === null
      ? { kind: 'error', reason: 'failed' }
      : measureLegMatchesUsing(result.current, using)
        ? parseLeg(result.current, result.samples)
        : null)
    : null;
  const tunnelDisplay: LegDisplay | null = result ? parseLeg(result.tunnel, result.samples) : null;
  const routeTiming = routeDisplay?.kind === 'ok' ? routeDisplay.timing : undefined;
  const tunnelTiming = tunnelDisplay?.kind === 'ok' ? tunnelDisplay.timing : undefined;
  const routeFailed = routeDisplay?.kind === 'error';
  const tunnelFailed = tunnelDisplay?.kind === 'error';
  const routeSubline = legSublineText(t, routeDisplay);
  const tunnelSubline = legSublineText(t, tunnelDisplay);

  const showTunnelComparison = !onTunnel && (canMeasure || tunnelDisplay !== null);
  const reservingMeasureShape = canMeasure && running && !result;
  // One shared scale across both routes when both belong to the current route's measurement; if
  // one leg failed, the other keeps its bar on its own scale while the failed leg shows 「没能测」
  // and an empty bar track. When only `current` mismatched after a handover (`routeDisplay === null`),
  // omit the comparison bars until re-measured while keeping the tunnel figure and ↻ action.
  const hasMatchedPair = routeDisplay !== null && tunnelDisplay !== null;
  const scale = showTunnelComparison && hasMatchedPair && (routeTiming || tunnelTiming)
    ? Math.max(1, routeTiming?.median ?? 0, tunnelTiming?.median ?? 0)
    : undefined;

  const atParts = result ? timeParts(new Date(result.measuredAt).toISOString(), i18n.language) : null;
  const doneAt = atParts ? t(AT_KEYS[atParts.day], { date: atParts.date, time: atParts.time }) : null;

  const note = onTunnel && appDirect ? appDirectNoteText(t, appDirect) : null;
  const errorText = !running && measure?.error
    ? t(measure.error === 'busy' ? 'devices.connection.measure.busy' : 'devices.connection.measure.unreadable')
    : null;

  const runningInline = (
    <span role="status" aria-live="polite" className="inline-flex items-center gap-1.5 text-[12px] text-muted">
      <LoaderCircle aria-hidden className="size-3.5 motion-safe:animate-spin" />
      {t('devices.connection.measure.running')}
    </span>
  );
  const runButton = (
    <Button type="button" variant="outline" size="xs" className="h-7" onClick={onMeasure}>
      {t('devices.connection.measure.run')}
    </Button>
  );
  const phoneAction = !result
    ? (running ? runningInline : canMeasure ? runButton : undefined)
    : undefined;

  const SelfIcon = selfKind === 'phone' ? Smartphone : Monitor;
  const desktopLines = onTunnel
    ? [{ kind: 'tunnel' as const, inUse: true, ms: tunnelTiming?.median, failed: tunnelFailed, timing: tunnelTiming, subline: tunnelSubline }]
    : showTunnelComparison
      ? [
        { kind, family, inUse: true, ms: routeFailed ? undefined : (routeTiming?.median ?? liveMs), failed: routeFailed, timing: routeTiming, subline: routeSubline },
        { kind: 'tunnel' as const, inUse: false, ms: tunnelTiming?.median, failed: tunnelFailed, timing: tunnelTiming, subline: tunnelSubline },
      ]
      : [{ kind, family, inUse: true, ms: routeFailed ? undefined : (routeTiming?.median ?? liveMs), failed: routeFailed, timing: routeTiming, subline: routeSubline }];

  return (
    <>
      {/* Phone: flat tinted band inside the card (no card inside card, no radius/border/shadow). */}
      <section
        data-testid="this-device-route-phone"
        className={clsx('flex flex-col gap-3 px-5 py-3.5 md:hidden', !standalone && 'border-t border-border', bandTint(kind))}
      >
        <div className="flex min-h-7 items-center justify-between gap-3">
          <span className="text-[12px] font-semibold tracking-wide text-foreground/70">{t('devices.list.thisDevice')}</span>
          {result && (
            <span className="flex items-center gap-1 text-[11.5px] text-muted">
              {running ? runningInline : (
                <>
                  {doneAt}
                  {canMeasure && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      aria-label={t('devices.connection.measure.run')}
                      title={t('devices.connection.measure.run')}
                      className="size-7 text-muted"
                      onClick={onMeasure}
                    >
                      <RefreshCw className="size-3.5" />
                    </Button>
                  )}
                </>
              )}
            </span>
          )}
        </div>
        {onTunnel ? (
          <PhoneRow
            kind="tunnel"
            inUse
            figure={tunnelTiming?.median}
            failed={tunnelFailed}
            timing={tunnelTiming}
            subline={tunnelSubline}
            reserveSubline={reservingMeasureShape}
            action={phoneAction}
          />
        ) : (
          <>
            <PhoneRow
              kind={kind}
              family={family}
              inUse
              figure={routeFailed ? undefined : (routeTiming?.median ?? liveMs)}
              failed={routeFailed}
              timing={routeTiming}
              subline={routeSubline}
              scale={scale}
              reserveBar={showTunnelComparison && (reservingMeasureShape || routeFailed)}
              reserveSubline={reservingMeasureShape}
            />
            {showTunnelComparison && (
              <PhoneRow
                kind="tunnel"
                figure={tunnelTiming?.median}
                failed={tunnelFailed}
                timing={tunnelTiming}
                subline={tunnelSubline}
                scale={scale}
                reserveBar={reservingMeasureShape || tunnelFailed}
                reserveSubline={reservingMeasureShape}
                action={phoneAction}
              />
            )}
          </>
        )}
        {note && <p className="text-[12px] leading-relaxed text-gold-ink">{note}</p>}
        {errorText && <p role="status" aria-live="polite" className="text-[12px] leading-relaxed text-gold-ink">{errorText}</p>}
      </section>

      {/* Desktop (variant C): each route is a row on the 我的设备 grid. */}
      <div
        data-testid="this-device-route-desktop"
        className={clsx('hidden md:block', !standalone && 'border-t border-border', bandTint(kind))}
      >
        {desktopLines.map((line, idx) => {
          const isLast = idx === desktopLines.length - 1;
          const desktopSubline = joinParts(t, [line.inUse ? t('devices.list.thisDevice') : null, line.subline]);
          const showDesktopSubline = Boolean(desktopSubline) || reservingMeasureShape;
          return (
            <div key={line.kind} className={clsx('flex items-center gap-3.5 px-5 py-3', idx > 0 && 'border-t border-border/60')}>
              {line.inUse
                ? <IconTile tone="on"><SelfIcon size={18} /></IconTile>
                : <IconTile><Cloud size={18} /></IconTile>}
              <div className="flex w-[260px] shrink-0 flex-col gap-0.5">
                <DesktopRouteName kind={line.kind} family={'family' in line ? line.family : undefined} inUse={line.inUse} />
                {showDesktopSubline && (
                  <span
                    aria-hidden={!desktopSubline || undefined}
                    className="min-h-[17px] pl-4 text-[11.5px] leading-[17px] tabular-nums text-muted"
                  >
                    {desktopSubline}
                  </span>
                )}
              </div>
              <span className="min-w-0 flex-1">
                {scale !== undefined && line.timing
                  ? <DesktopBar kind={line.kind} timing={line.timing} scale={scale} inUse={line.inUse} />
                  : showTunnelComparison && (reservingMeasureShape || line.failed)
                    ? <span aria-hidden className="block h-1.5 w-full overflow-hidden rounded-full bg-field" />
                    : null}
              </span>
              {isLast && running && !result ? (
                <span role="status" aria-live="polite" className="inline-flex shrink-0 items-center gap-1.5 text-[12px] text-muted">
                  <LoaderCircle aria-hidden className="size-3.5 motion-safe:animate-spin" />
                  {t('devices.connection.measure.running')}
                </span>
              ) : (
                <>
                  <span className="w-[72px] shrink-0 text-right"><DesktopFigure ms={line.ms} failed={line.failed} inUse={line.inUse} /></span>
                  <span className="flex w-7 shrink-0 justify-end">
                    {isLast && running && (
                      <span role="status" aria-live="polite" aria-label={t('devices.connection.measure.running')} className="inline-flex items-center justify-center">
                        <LoaderCircle aria-hidden className="size-3.5 text-muted motion-safe:animate-spin" />
                      </span>
                    )}
                    {isLast && !running && canMeasure && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        aria-label={t('devices.connection.measure.run')}
                        title={joinParts(t, [doneAt, t('devices.connection.measure.run')])}
                        className="size-7 text-muted"
                        onClick={onMeasure}
                      >
                        <RefreshCw className="size-3.5" />
                      </Button>
                    )}
                  </span>
                </>
              )}
            </div>
          );
        })}
        {note && <div className="pb-3 pl-[70px] pr-5"><p className="text-[12px] leading-relaxed text-gold-ink">{note}</p></div>}
        {errorText && <div className="pb-3 pl-[70px] pr-5"><p role="status" aria-live="polite" className="text-[12px] leading-relaxed text-gold-ink">{errorText}</p></div>}
      </div>
    </>
  );
}
