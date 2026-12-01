import React from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { Check, CircleDashed, Info } from 'lucide-react';

import type { TrialSignInStatus } from '@/lib/customAssistants';

export type CapabilitySnapshot = {
  canConverse: boolean | null;
  canResume: boolean | null;
  offersModels: boolean | null;
  signIn: TrialSignInStatus | null;
};

type RowSpec = {
  key: 'chat' | 'resume' | 'model' | 'auth';
  state: 'pending' | 'ok' | 'neutral' | 'action';
  label: string;
};

/**
 * Capability result card for "Add another assistant" and inline backend tests.
 *
 * Contract rules:
 * - While trying (`checking=true`), rows start pending and settle individually as
 *   NDJSON progress updates arrive (no layout jump: every row holds `min-h-[44px]`).
 * - When `signIn === 'needs_sign_in'`, the sign-in line comes FIRST (gold) and the
 *   chat row is omitted because no real message could go through.
 * - When `signIn === 'unknown'` ("could not tell"), the sign-in row is omitted
 *   altogether (never adds a fifth state).
 */
export const CapabilityResultCard: React.FC<{
  snapshot: CapabilitySnapshot;
  checking: boolean;
}> = ({ snapshot, checking }) => {
  const { t } = useTranslation();

  const needsSignIn = !checking && snapshot.signIn === 'needs_sign_in';
  const signInUnknown = !checking && snapshot.signIn === 'unknown';

  const authRow: RowSpec = {
    key: 'auth',
    state: checking || snapshot.signIn === null
      ? 'pending'
      : snapshot.signIn === 'usable'
        ? 'ok'
        : 'action',
    label:
      checking || snapshot.signIn === null || snapshot.signIn === 'usable'
        ? t('settings.backends.addAssistant.capSignedIn')
        : t('settings.backends.addAssistant.capNeedsSignIn'),
  };

  const chatRow: RowSpec = {
    key: 'chat',
    state: checking || snapshot.canConverse === null
      ? 'pending'
      : snapshot.canConverse
        ? 'ok'
        : 'neutral',
    label: t('settings.backends.addAssistant.capCanChat'),
  };

  const resumeRow: RowSpec = {
    key: 'resume',
    state: snapshot.canResume === null
      ? 'pending'
      : snapshot.canResume
        ? 'ok'
        : 'neutral',
    label:
      snapshot.canResume === null || snapshot.canResume
        ? t('settings.backends.addAssistant.capCanResume')
        : t('settings.backends.addAssistant.capResumeFallback'),
  };

  const modelRow: RowSpec = {
    key: 'model',
    state: snapshot.offersModels === null
      ? 'pending'
      : snapshot.offersModels
        ? 'ok'
        : 'neutral',
    label:
      snapshot.offersModels === null || snapshot.offersModels
        ? t('settings.backends.addAssistant.capCanChooseModel')
        : t('settings.backends.addAssistant.capModelFallback'),
  };

  const rows: RowSpec[] = needsSignIn
    ? [authRow, resumeRow, modelRow]
    : signInUnknown
      ? [chatRow, resumeRow, modelRow]
      : [chatRow, resumeRow, modelRow, authRow];

  return (
    <div
      className="shrink-0 divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0"
      data-acp-result-card=""
      aria-live="polite"
      aria-busy={checking || undefined}
    >
      {rows.map((row) => {
        const settled = row.state !== 'pending';
        return (
          <div
            key={row.key}
            data-cap-row={row.key}
            data-cap-state={row.state}
            data-settled={settled ? 'true' : 'false'}
            className="add-assistant-cap-row flex min-h-[44px] items-center gap-3 px-4 py-2.5"
          >
            {row.state === 'pending' ? (
              <span
                className="flex size-5 shrink-0 items-center justify-center rounded-full bg-field text-muted"
                aria-hidden="true"
              >
                <CircleDashed className="size-3.5" />
              </span>
            ) : row.state === 'ok' ? (
              <span
                className="add-assistant-cap-mark flex size-5 shrink-0 items-center justify-center rounded-full bg-mint-soft text-mint-ink"
                aria-hidden="true"
              >
                <Check className="size-3.5 stroke-[2.5]" />
              </span>
            ) : row.state === 'action' ? (
              <span
                className="add-assistant-cap-mark flex size-5 shrink-0 items-center justify-center rounded-full bg-gold/15 text-gold-ink"
                aria-hidden="true"
              >
                <Info className="size-3.5" />
              </span>
            ) : (
              <span
                className="add-assistant-cap-mark flex size-5 shrink-0 items-center justify-center rounded-full bg-field text-muted"
                aria-hidden="true"
              >
                <span className="size-1.5 rounded-full bg-muted" />
              </span>
            )}
            <span
              className={clsx(
                'min-w-0 flex-1 text-[13px] leading-snug',
                row.state === 'pending'
                  ? 'text-muted'
                  : row.state === 'ok'
                    ? 'font-medium text-foreground'
                    : row.state === 'action'
                      ? 'font-medium text-gold-ink'
                      : 'text-muted',
              )}
            >
              {row.label}
              {row.state === 'pending' && (
                <span className="sr-only"> {t('common.loading')}</span>
              )}
            </span>
          </div>
        );
      })}
    </div>
  );
};
