// Settings › Experimental › Topics: owner-only switch for the one-list Workbench
// (`experimental.topic-list`). The row on the Experimental list only navigates
// here and never carries a switch; turning the switch notifies the open app only
// after the server answers (once it has committed any session moves in the same
// transaction), never at the tap.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link, Navigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, ChevronRight, LayoutList } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { SETTINGS_LANDING_PATH } from '@/lib/adminNavigation';
import { announceExperimentsChanged, EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { SettingsPageShell } from '../SettingsPageShell';
import { SettingsPanel, ToggleSwitch } from '../SettingsPrimitives';
import { topicListSettingApi } from './topicListSettingApi';

export const EXPERIMENTAL_PATH = '/settings/experimental';
export const TOPICS_EXPERIMENT_PATH = `${EXPERIMENTAL_PATH}/topics`;

/** Owner-only row on Settings › Experimental. Opens the detail page; never carries a switch. */
export function TopicListExperimentRow() {
  const { t } = useTranslation();
  const enabled = useTopicListEnabled();
  return (
    <Link
      to={TOPICS_EXPERIMENT_PATH}
      data-experiment="topic-list"
      className="flex min-h-16 items-center gap-3 border-t border-border px-4 py-3.5 hover:bg-surface-wash md:px-5"
    >
      <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
        <LayoutList aria-hidden className="size-4 text-mint-ink" />
      </span>
      <span className="flex min-w-0 flex-1 flex-col gap-1 md:grid md:grid-cols-[minmax(0,1fr)_auto] md:gap-x-3">
        <span className="flex flex-wrap items-center justify-between gap-2 md:contents">
          <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.topicList.title')}</span>
          <span className="inline-flex shrink-0 whitespace-nowrap md:col-start-2 md:row-span-2 md:row-start-1 md:self-center">
            {enabled ? (
              <Badge variant="success" className="shrink-0">{t('settings.experimental.topicList.badgeOn')}</Badge>
            ) : (
              <Badge variant="secondary" className="shrink-0">{t('settings.experimental.topicList.badgeOff')}</Badge>
            )}
          </span>
        </span>
        <span className="text-[12px] leading-relaxed text-muted md:col-start-1 md:row-start-2">
          {t('settings.experimental.topicList.summary')}
        </span>
      </span>
      <ChevronRight aria-hidden className="size-4 shrink-0 text-muted" />
    </Link>
  );
}

export const SettingsTopicListPage: React.FC = () => {
  const { capabilities, provisional } = useInstanceAuthorization();
  if (provisional) return null; // Wait for settled capabilities; never decide on replayed ones.
  // A direct URL obeys the same capability rule as the Experimental section.
  if (!capabilities.is_instance_owner) return <Navigate to={SETTINGS_LANDING_PATH} replace />;
  return <TopicListOwnerPage />;
};

const TopicListOwnerPage: React.FC = () => {
  const { t } = useTranslation();
  const sessionEnabled = useTopicListEnabled();
  const [confirmed, setConfirmed] = useState<boolean | null>(null);
  const [pendingDesired, setPendingDesired] = useState<boolean | null>(null);
  const [errorKind, setErrorKind] = useState<'load' | 'save' | null>(null);

  const liveRef = useRef(true);
  const confirmedRef = useRef<boolean | null>(null);
  const desiredRef = useRef<boolean | null>(null);
  const loopRunningRef = useRef(false);
  const notifyingSelfRef = useRef(false);
  const readEpochRef = useRef(0);

  useEffect(() => {
    liveRef.current = true;
    const epoch = ++readEpochRef.current;
    const controller = new AbortController();
    topicListSettingApi.get(controller.signal).then(
      (next) => {
        if (!liveRef.current || readEpochRef.current !== epoch || controller.signal.aborted) return;
        confirmedRef.current = next.enabled;
        setConfirmed(next.enabled);
        setErrorKind(null);
      },
      () => {
        if (!liveRef.current || readEpochRef.current !== epoch || controller.signal.aborted) return;
        setErrorKind('load');
      },
    );
    return () => {
      liveRef.current = false;
      controller.abort();
    };
  }, []);

  useEffect(() => {
    let controller: AbortController | null = null;
    const onChanged = () => {
      if (!liveRef.current || loopRunningRef.current || notifyingSelfRef.current) return;
      controller?.abort();
      controller = new AbortController();
      const currentController = controller;
      const epoch = ++readEpochRef.current;
      void topicListSettingApi.get(currentController.signal).then(
        (next) => {
          if (!liveRef.current || loopRunningRef.current || readEpochRef.current !== epoch || currentController.signal.aborted) {
            return;
          }
          const changed = confirmedRef.current !== next.enabled;
          confirmedRef.current = next.enabled;
          setConfirmed(next.enabled);
          if (changed) setErrorKind(null);
        },
        () => undefined,
      );
    };
    window.addEventListener(EXPERIMENTS_CHANGED_EVENT, onChanged);
    return () => {
      controller?.abort();
      window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, onChanged);
    };
  }, []);

  // Serialize PUT mutations so two quick turns never race on the server and
  // always settle on the last requested value. List turnover happens only after
  // the server answers (and commits any moves), never at the tap.
  const drainSaves = useCallback(async () => {
    if (loopRunningRef.current) return;
    loopRunningRef.current = true;
    let settledServerValue: boolean | null = null;
    let lastFailed = false;
    try {
      while (desiredRef.current !== null) {
        const target = desiredRef.current;
        if (confirmedRef.current === target && !lastFailed) {
          desiredRef.current = null;
          break;
        }
        try {
          const next = await topicListSettingApi.setEnabled(target);
          confirmedRef.current = next.enabled;
          settledServerValue = next.enabled;
          lastFailed = false;
          if (liveRef.current) {
            setConfirmed(next.enabled);
            setErrorKind(null);
          }
          if (desiredRef.current === target) {
            desiredRef.current = null;
          }
        } catch {
          lastFailed = true;
          if (desiredRef.current === target) {
            desiredRef.current = null;
            if (liveRef.current) {
              setErrorKind('save');
            }
          }
        }
      }
    } finally {
      loopRunningRef.current = false;
      if (liveRef.current) {
        setPendingDesired(null);
      }
      if (settledServerValue !== null) {
        notifyingSelfRef.current = true;
        try {
          announceExperimentsChanged();
        } finally {
          notifyingSelfRef.current = false;
        }
      }
    }
  }, []);

  const handleToggle = useCallback(() => {
    if (confirmedRef.current === null) return;
    const currentShown = desiredRef.current ?? confirmedRef.current;
    const nextTarget = !currentShown;
    readEpochRef.current += 1;
    desiredRef.current = nextTarget;
    setPendingDesired(nextTarget);
    setErrorKind(null);
    void drainSaves();
  }, [drainSaves]);

  const displayedEnabled = pendingDesired ?? confirmed ?? sessionEnabled;

  return (
    <div className="flex flex-col gap-4">
      <Link
        to={EXPERIMENTAL_PATH}
        className="hidden w-fit items-center gap-1.5 rounded-sm text-xs font-medium text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring md:inline-flex"
      >
        <ArrowLeft aria-hidden className="size-3.5" />
        {t('settings.sections.experimental')}
      </Link>
      <SettingsPageShell
        activeTab="experimental"
        title={t('settings.experimental.topicList.title')}
        subtitle={t('settings.experimental.topicList.summary')}
      >
        <SettingsPanel
          variant="preference"
          title={t('settings.experimental.topicList.title')}
          description={t('settings.experimental.topicList.description')}
          actions={(
            <ToggleSwitch
              enabled={displayedEnabled}
              disabled={confirmed === null}
              onClick={handleToggle}
              label={t('settings.experimental.topicList.title')}
            />
          )}
        />
        {errorKind && (
          <p role="alert" className="text-[12px] text-destructive">
            {t(errorKind === 'save'
              ? 'settings.experimental.topicList.saveFailed'
              : 'settings.experimental.topicList.loadFailed')}
          </p>
        )}
      </SettingsPageShell>
    </div>
  );
};
