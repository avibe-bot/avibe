// The middle of the diagram: the thing everything above feeds and everything below
// draws from.
//
// The card is the engine's only status surface on this screen. What the lifecycle
// reports — installing, starting, a classified failure, or running — is said here,
// on the object it is about, rather than in a banner somewhere else on the page. A
// running-but-degraded engine still routes, so it reads as running; saying otherwise
// would push someone to repair something that is working.
import type { FC } from 'react';
import { ExternalLink, RefreshCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { GatewayAdoptionFailure } from '@/components/settings/models/gatewayAdoption';
import type { RuntimeDownloadProgress } from '@/components/settings/models/types';
import { Button } from '@/components/ui/button';
import type { TranslationKey } from '@/i18n/types';

export type GatewayPhase = 'idle' | 'installing' | 'starting' | 'running' | 'failed' | 'unsupported';

const PHASE_LINE = {
  idle: 'onboarding.providers.gatewayTagline',
  installing: 'onboarding.providers.gatewayInstalling',
  starting: 'onboarding.providers.gatewayStarting',
  running: 'onboarding.providers.gatewayTagline',
  failed: 'onboarding.providers.gatewayNotReady',
  unsupported: 'onboarding.providers.gatewayUnsupported',
} as const satisfies Record<GatewayPhase, TranslationKey>;

const BUSY: ReadonlySet<GatewayPhase> = new Set<GatewayPhase>(['installing', 'starting']);

const BYTES_PER_MB = 1_000_000;

const formatDownloadProgressMb = (
  progress: RuntimeDownloadProgress | null | undefined,
): { downloaded: number; total: number } | null => {
  if (!progress) return null;
  const { downloaded_bytes: downloadedBytes, total_bytes: totalBytes } = progress;
  if (
    typeof totalBytes !== 'number'
    || !Number.isFinite(totalBytes)
    || totalBytes <= 0
    || typeof downloadedBytes !== 'number'
    || !Number.isFinite(downloadedBytes)
    || downloadedBytes < 0
  ) {
    return null;
  }
  const total = Math.max(1, Math.round(totalBytes / BYTES_PER_MB));
  const downloaded = Math.min(total, Math.max(0, Math.round(downloadedBytes / BYTES_PER_MB)));
  return { downloaded, total };
};

/** Where 「查看安装指南」 goes: the guide the contract names, in the language the
 *  person is reading. It ships a Chinese counterpart, and sending someone who is
 *  reading Chinese to the English file is a worse answer than the docs root — which
 *  is what this used to be, and which left them to find the page themselves while
 *  the screen they are on is the one they cannot get past. */
const INSTALL_GUIDE_URL = {
  en: 'https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI.md',
  zh: 'https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI_ZH.md',
} as const;

const installGuideUrl = (language: string): string =>
  (language.toLowerCase().startsWith('zh') ? INSTALL_GUIDE_URL.zh : INSTALL_GUIDE_URL.en);

/**
 * @param failedStep Which step of the lifecycle failed, published as a DOM hook
 *   rather than as copy: the two failure sentences C1 ships do not name a step,
 *   and inventing a third that does would be copy this screen made up. It is what
 *   a bug report and a test can read off the rendered card.
 * @param onRetry Absent means the state has no recovery from here. Both failure
 *   lines ask for one ("Try again", "Recheck availability"), so the card carries
 *   it: the engine is what failed, and an action about it belongs on it rather
 *   than in the footer, which is claimed by whatever the person came here to do.
 */
export const GatewayCard: FC<{
  phase: GatewayPhase;
  failedStep?: GatewayAdoptionFailure['step'] | null;
  downloadProgress?: RuntimeDownloadProgress | null;
  downloadStopped?: boolean;
  onRetry?: (() => void) | null;
}> = ({ phase, failedStep, downloadProgress, downloadStopped = false, onRetry }) => {
  const { t, i18n } = useTranslation();
  const busy = BUSY.has(phase);
  const bad = phase === 'failed' || phase === 'unsupported';
  const progressMb = phase === 'installing' ? formatDownloadProgressMb(downloadProgress) : null;
  const stoppedDownload = phase === 'failed' && downloadStopped;
  const liveStatusLine = phase === 'installing'
    ? t('onboarding.providers.gatewayInstalling')
    : stoppedDownload
      ? t('onboarding.providers.gatewayDownloadStopped')
      : t(PHASE_LINE[phase]);
  const statusLine = phase === 'installing' && progressMb !== null
    ? t('onboarding.providers.gatewayInstallingProgress', progressMb)
    : liveStatusLine;

  return (
    <div
      className="setup-gateway"
      data-state={phase}
      {...(bad && failedStep ? { 'data-failed-step': failedStep } : {})}
      {...(stoppedDownload ? { 'data-failure-kind': 'download-stopped' } : {})}
    >
      <span className="setup-gateway-name">{t('onboarding.providers.gatewayName')}</span>
      <span
        className="setup-gateway-tagline"
        {...(bad ? { 'data-tone': 'error' } : {})}
        {...(progressMb === null ? { role: 'status', 'aria-live': 'polite' as const } : {})}
      >
        {busy && (
          <RefreshCw
            className="setup-gateway-spinner motion-safe:animate-spin inline-block align-[-2px] me-1.5"
            aria-hidden="true"
          />
        )}
        {statusLine}
      </span>
      {/* While MB progress is ticking, keep polite live announcements on the stable
          phase sentence without re-reading the changing byte count every 2 s. */}
      {progressMb !== null && (
        <span className="sr-only" role="status" aria-live="polite">
          {liveStatusLine}
        </span>
      )}
      {bad && onRetry && (
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="setup-gateway-retry"
          onClick={onRetry}
        >
          {t('common.retry')}
        </Button>
      )}
      {/* Rechecking availability is the only thing this screen can do about an
          unsupported host, and on its own it is a button that will keep saying no.
          The guide is the other half of that answer — what would have to change for
          the recheck to come back differently — which is why C1 ships the label. */}
      {phase === 'unsupported' && (
        <Button variant="link" size="sm" className="setup-gateway-help gap-1.5 px-0" asChild>
          <a href={installGuideUrl(i18n.language)} target="_blank" rel="noopener noreferrer">
            {t('onboarding.providers.gatewayEnvironmentHelp')}
            <ExternalLink className="size-[13px]" aria-hidden="true" />
          </a>
        </Button>
      )}
    </div>
  );
};
