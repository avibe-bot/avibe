// Settings › Experimental › Topics: owner-only switch for the one-list Workbench
// (`experimental.topic-list`). The row on the Experimental list only navigates
// here and never carries a switch; turning the switch notifies the open app only
// after the server answers (once it has committed any session moves in the same
// transaction), never at the tap.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link, Navigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, ChevronRight, LayoutList, LoaderCircle } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { SETTINGS_LANDING_PATH } from '@/lib/adminNavigation';
import { announceExperimentsChanged, EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { onPageReactivated } from '@/lib/pageActivity';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { SettingsPageShell } from '../SettingsPageShell';
import { SettingsPanel } from '../SettingsPrimitives';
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
  const [saving, setSaving] = useState(false);
  const [retryingLoad, setRetryingLoad] = useState(true);
  const [errorKind, setErrorKind] = useState<'load' | 'save' | null>(null);

  const liveRef = useRef(true);
  const confirmedRef = useRef<boolean | null>(null);
  const desiredRef = useRef<boolean | null>(null);
  const loopRunningRef = useRef(false);
  const notifyingSelfRef = useRef(false);
  const eventDuringLoopRef = useRef(false);
  const errorKindRef = useRef<'load' | 'save' | null>(null);
  const readEpochRef = useRef(0);
  const activeReadControllerRef = useRef<AbortController | null>(null);
  const prevSessionEnabledRef = useRef(sessionEnabled);

  useEffect(() => {
    errorKindRef.current = errorKind;
  }, [errorKind]);

  // Every setState happens inside the request's promise callbacks, never synchronously in an effect.
  const readSetting = useCallback((mode: 'load' | 'refresh') => {
    if (loopRunningRef.current) return Promise.resolve();
    activeReadControllerRef.current?.abort();
    const controller = new AbortController();
    activeReadControllerRef.current = controller;
    const epoch = ++readEpochRef.current;
    return topicListSettingApi.get(controller.signal).then(
      (next) => {
        if (!liveRef.current || loopRunningRef.current || readEpochRef.current !== epoch || controller.signal.aborted) {
          return;
        }
        const changed = confirmedRef.current !== next.enabled;
        confirmedRef.current = next.enabled;
        setConfirmed(next.enabled);
        if (mode === 'load' || changed || errorKindRef.current === 'load') {
          setErrorKind(null);
        }
      },
      () => {
        if (!liveRef.current || loopRunningRef.current || readEpochRef.current !== epoch || controller.signal.aborted) {
          return;
        }
        if (mode === 'load' && confirmedRef.current === null) {
          setErrorKind('load');
        }
      },
    ).finally(() => {
      if (activeReadControllerRef.current === controller) {
        activeReadControllerRef.current = null;
      }
      if (mode === 'load' && liveRef.current && readEpochRef.current === epoch) {
        setRetryingLoad(false);
      }
    });
  }, []);

  useEffect(() => {
    liveRef.current = true;
    void readSetting('load');
    return () => {
      liveRef.current = false;
      activeReadControllerRef.current?.abort();
      activeReadControllerRef.current = null;
    };
  }, [readSetting]);

  useEffect(() => {
    const onChanged = () => {
      if (!liveRef.current || notifyingSelfRef.current) return;
      if (loopRunningRef.current) {
        eventDuringLoopRef.current = true;
        return;
      }
      void readSetting(confirmedRef.current === null ? 'load' : 'refresh');
    };
    window.addEventListener(EXPERIMENTS_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, onChanged);
  }, [readSetting]);

  // If the page stands in an error state when the user returns to the front,
  // try one fresh read so a transient outage clears without forcing a reload.
  useEffect(() => onPageReactivated(() => {
    if (!liveRef.current || loopRunningRef.current) return;
    if (errorKindRef.current === 'load') {
      void readSetting('load');
    } else if (errorKindRef.current === 'save') {
      void readSetting('refresh');
    }
  }), [readSetting]);

  // Follow `/api/session` (`useTopicListEnabled`) when another window turns the
  // switch and this page's own setting read fails.
  useEffect(() => {
    if (prevSessionEnabledRef.current === sessionEnabled) return;
    prevSessionEnabledRef.current = sessionEnabled;
    if (loopRunningRef.current) return;
    if (confirmedRef.current !== null) {
      const changed = confirmedRef.current !== sessionEnabled;
      confirmedRef.current = sessionEnabled;
      setConfirmed(sessionEnabled);
      if (changed) setErrorKind(null);
    } else {
      void readSetting('load');
    }
  }, [readSetting, sessionEnabled]);

  // Serialize PUT mutations so two quick turns never race on the server and
  // always settle on the last requested value. Notify the open app right after
  // the last successful PUT (never at the tap), then read the setting once
  // (no-store) after every drained loop (failed ones too) so the switch always
  // shows the server's true position.
  const drainSaves = useCallback(async () => {
    if (loopRunningRef.current) return;
    loopRunningRef.current = true;
    setSaving(true);
    let lastAnnounced = confirmedRef.current;
    let dirtyForAnnounce = false;
    let lastFailedTarget: boolean | null = null;
    let extraEventReconciles = 0;

    const announce = () => {
      notifyingSelfRef.current = true;
      try {
        announceExperimentsChanged();
      } finally {
        notifyingSelfRef.current = false;
      }
    };

    try {
      for (;;) {
        while (desiredRef.current !== null) {
          const target = desiredRef.current;
          if (confirmedRef.current === target && lastFailedTarget === null) {
            desiredRef.current = null;
            break;
          }
          try {
            const next = await topicListSettingApi.setEnabled(target);
            confirmedRef.current = next.enabled;
            dirtyForAnnounce = true;
            lastFailedTarget = null;
            if (liveRef.current) {
              setConfirmed(next.enabled);
              setErrorKind(null);
            }
            if (desiredRef.current === target) {
              desiredRef.current = null;
            }
          } catch {
            lastFailedTarget = target;
            if (desiredRef.current === target) {
              desiredRef.current = null;
              if (liveRef.current) {
                setPendingDesired(null);
                setErrorKind('save');
              }
            }
          }
        }

        // Tell the open app right after the last successful PUT, before the
        // reconcile read that follows.
        if (dirtyForAnnounce) {
          dirtyForAnnounce = false;
          lastAnnounced = confirmedRef.current;
          announce();
        }

        if (!liveRef.current) break;

        // Reconcile once with the server's actual state after draining all taps.
        eventDuringLoopRef.current = false;
        activeReadControllerRef.current?.abort();
        const controller = new AbortController();
        activeReadControllerRef.current = controller;
        const epoch = ++readEpochRef.current;
        try {
          const latest = await topicListSettingApi.get(controller.signal);
          if (desiredRef.current !== null) continue;
          if (readEpochRef.current === epoch && !controller.signal.aborted) {
            confirmedRef.current = latest.enabled;
            if (liveRef.current) {
              setConfirmed(latest.enabled);
              if (lastFailedTarget !== null && latest.enabled !== lastFailedTarget) {
                setErrorKind('save');
              } else {
                lastFailedTarget = null;
                setErrorKind(null);
              }
            }
          }
        } catch {
          if (desiredRef.current !== null) continue;
          if (lastFailedTarget !== null && liveRef.current) {
            setErrorKind('save');
          }
        } finally {
          if (activeReadControllerRef.current === controller) {
            activeReadControllerRef.current = null;
          }
        }

        if (desiredRef.current !== null) continue;
        if (eventDuringLoopRef.current && extraEventReconciles < 2 && liveRef.current) {
          extraEventReconciles += 1;
          continue;
        }
        break;
      }
    } finally {
      loopRunningRef.current = false;
      if (liveRef.current) {
        setSaving(false);
        setPendingDesired(null);
      }
      if (confirmedRef.current !== lastAnnounced) {
        announce();
      }
    }
  }, []);

  const handleToggle = useCallback(() => {
    if (confirmedRef.current === null) return;
    const currentShown = desiredRef.current ?? confirmedRef.current;
    const nextTarget = !currentShown;
    readEpochRef.current += 1;
    activeReadControllerRef.current?.abort();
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
            // The busy sign stands beside the switch and takes no room, so the switch never moves under
            // the finger: after it where the switch sits under its line (a phone), before it where the
            // switch closes the row. It waits as a skeleton does, so a quick answer shows none.
            <span className="relative inline-flex items-center">
              <Switch
                size="md"
                checked={displayedEnabled}
                onCheckedChange={handleToggle}
                disabled={confirmed === null}
                aria-busy={saving || undefined}
                label={t('settings.experimental.topicList.title')}
              />
              {saving && (
                <span className="pointer-events-none absolute inset-y-0 left-full ml-2 flex animate-skeleton-reveal items-center motion-reduce:animate-none sm:left-auto sm:right-full sm:ml-0 sm:mr-2">
                  <LoaderCircle aria-hidden="true" className="size-3.5 animate-spin text-muted" />
                </span>
              )}
            </span>
          )}
        />
        {errorKind && (
          <div role="alert" className="flex flex-wrap items-center gap-2 text-[12px] text-destructive">
            <span>
              {t(errorKind === 'save'
                ? 'settings.experimental.topicList.saveFailed'
                : 'settings.experimental.topicList.loadFailed')}
            </span>
            {errorKind === 'load' && (
              <Button
                type="button"
                variant="ghost"
                size="xs"
                disabled={retryingLoad}
                onClick={() => {
                setRetryingLoad(true);
                void readSetting('load');
              }}
              >
                {t('common.retry')}
              </Button>
            )}
          </div>
        )}
      </SettingsPageShell>
    </div>
  );
};
