// Settings › Experimental › Information cocoon › Context rewrite › Session picker
// Route: /settings/experimental/source-filter/context
// Lets the instance owner choose an active Vibey Session (including permanent Bots)
// to open in the context editor. Running sessions are visibly disabled.
import React, { useEffect, useRef, useState } from 'react';
import clsx from 'clsx';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  ArrowLeft,
  ChevronRight,
  Info,
  Loader2,
  Pencil,
  RefreshCw,
} from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { SearchBox } from '@/components/ui/search-box';
import { useBots } from '@/context/BotsContext';
import { isAuthorizationRefusal } from '@/lib/apiClient/authRefusal';
import { resolveSessionDisplayTitle } from '@/lib/bots';
import { SettingsPageShell } from '../SettingsPageShell';
import { contextRewriteSettingApi } from './contextRewriteApi';
import { sourceFilterApi, type SourceFilterSessionEntry } from './sourceFilterApi';

const SEARCH_DEBOUNCE_MS = 220;

export const ContextRewriteSessionPickerPage: React.FC = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { botForSession, displayName: botDisplayName } = useBots();

  const [featureState, setFeatureState] = useState<'loading' | 'enabled' | 'disabled' | 'failed'>('loading');
  const [settingRetryNonce, setSettingRetryNonce] = useState(0);
  const [query, setQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [refreshNonce, setRefreshNonce] = useState(0);
  const [listState, setListState] = useState<{
    key: string;
    query: string;
    sessions: SourceFilterSessionEntry[];
    nextPage: number | null;
    loaded: boolean;
    error: boolean;
  } | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const listControllerRef = useRef<AbortController | null>(null);

  const requestKey = `${debouncedQuery}::${refreshNonce}`;
  const sameQuery = listState !== null && listState.query === debouncedQuery;
  const sessions = sameQuery ? listState.sessions : [];
  const nextPage = sameQuery ? listState.nextPage : null;
  const loaded = sameQuery ? listState.loaded : false;
  const error = listState?.key === requestKey ? listState.error : false;
  const loading = featureState === 'loading' || (featureState === 'enabled' && listState?.key !== requestKey);

  useEffect(() => {
    const controller = new AbortController();
    contextRewriteSettingApi
      .get(controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) {
          setFeatureState(res.enabled ? 'enabled' : 'disabled');
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setFeatureState('failed');
      });
    return () => controller.abort();
  }, [settingRetryNonce]);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    if (featureState !== 'enabled') return;
    listControllerRef.current?.abort();
    const controller = new AbortController();
    listControllerRef.current = controller;

    sourceFilterApi
      .listSessions({ q: debouncedQuery, page: 1, limit: 50, signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted) return;
        setListState({
          key: requestKey,
          query: debouncedQuery,
          sessions: res.sessions.filter((entry) => entry.selectable),
          nextPage: res.next_page,
          loaded: true,
          error: false,
        });
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        const refused = isAuthorizationRefusal(err);
        setListState((prev) => {
          const keepPrior = !refused && prev !== null && prev.query === debouncedQuery && prev.loaded;
          return {
            key: requestKey,
            query: debouncedQuery,
            sessions: keepPrior ? prev.sessions : [],
            nextPage: keepPrior ? prev.nextPage : null,
            loaded: keepPrior,
            error: true,
          };
        });
      });

    return () => controller.abort();
  }, [debouncedQuery, featureState, requestKey]);

  const handleLoadMore = async () => {
    if (!nextPage || loadingMore || loading) return;
    setLoadingMore(true);
    try {
      const res = await sourceFilterApi.listSessions({
        q: debouncedQuery,
        page: nextPage,
        limit: 50,
      });
      setListState((prev) => {
        if (!prev || prev.key !== requestKey) return prev;
        const seen = new Set(prev.sessions.map((item) => item.id));
        const additions = res.sessions.filter((item) => item.selectable && !seen.has(item.id));
        return {
          ...prev,
          sessions: [...prev.sessions, ...additions],
          nextPage: res.next_page,
          error: false,
        };
      });
    } catch {
      setListState((prev) => (prev && prev.key === requestKey ? { ...prev, error: true } : prev));
    } finally {
      setLoadingMore(false);
    }
  };

  return (
    <div className="flex flex-col gap-4">
      <Link
        to="/settings/experimental/source-filter"
        className="inline-flex w-fit items-center gap-1.5 text-[12px] font-medium text-muted hover:text-foreground"
      >
        <ArrowLeft className="size-3.5" aria-hidden="true" />
        {t('settings.experimental.sourceFilter.title')}
      </Link>

      <SettingsPageShell
        activeTab="experimental"
        title={t('settings.experimental.contextRewrite.pickerTitle')}
        subtitle={t('settings.experimental.contextRewrite.pickerSubtitle')}
      >
        {featureState === 'disabled' ? (
          <div className="flex flex-col gap-3 rounded-xl border border-edge bg-surface p-5 shadow-elevation-0">
            <p className="flex items-start gap-2.5 text-[13px] leading-relaxed text-foreground">
              <Info className="mt-0.5 size-4 shrink-0 text-cyan-ink" aria-hidden="true" />
              <span>{t('settings.experimental.contextRewrite.errors.featureOff')}</span>
            </p>
            <Link
              to="/settings/experimental"
              className="w-fit text-[12.5px] font-medium text-cyan-ink hover:underline"
            >
              {t('settings.experimental.contextRewrite.openExperimentalSettings')}
            </Link>
          </div>
        ) : featureState === 'failed' ? (
          <div
            role="alert"
            className="flex flex-col items-center gap-3 rounded-xl border border-edge bg-surface p-6 text-center shadow-elevation-0"
          >
            <p className="text-[13px] text-muted">{t('settings.experimental.contextRewrite.loadFailed')}</p>
            <Button
              type="button"
              variant="outline"
              size="xs"
              onClick={() => {
                setFeatureState('loading');
                setSettingRetryNonce((n) => n + 1);
              }}
            >
              {t('common.retry')}
            </Button>
          </div>
        ) : (
          <div className="overflow-hidden rounded-xl border border-edge bg-surface/85 shadow-elevation-1 backdrop-blur-xl">
            <div className="flex items-center gap-2 border-b border-border px-4 py-3">
              <SearchBox
                value={query}
                onValueChange={setQuery}
                size="sm"
                placeholder={t('settings.experimental.contextRewrite.pickerSearchPlaceholder')}
                aria-label={t('settings.experimental.contextRewrite.pickerSearchPlaceholder')}
                className="min-w-0 flex-1"
              />
              <Button
                type="button"
                variant="outline"
                size="xs"
                data-context-picker-refresh=""
                disabled={loading}
                onClick={() => setRefreshNonce((nonce) => nonce + 1)}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.refresh')}
              </Button>
            </div>

            {error && loaded && (
              <div
                role="alert"
                className="flex flex-wrap items-center justify-between gap-2 border-b border-destructive/25 bg-destructive/10 px-4 py-2.5 text-[12.5px] text-destructive-ink"
              >
                <span className="flex items-center gap-2">
                  <AlertCircle className="size-4 shrink-0" aria-hidden="true" />
                  <span>{t('waits.loadError')}</span>
                </span>
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  disabled={loading}
                  onClick={() => setRefreshNonce((nonce) => nonce + 1)}
                >
                  {t('common.retry')}
                </Button>
              </div>
            )}

            {loading && !loaded ? (
              <div className="flex items-center justify-center gap-2 py-12 text-[13px] text-muted">
                <Loader2 className="size-4 animate-spin" aria-hidden="true" />
                <span>{t('settings.experimental.contextRewrite.pickerLoading')}</span>
              </div>
            ) : error && !loaded ? (
              <div role="alert" className="flex flex-col items-center gap-3 px-4 py-10 text-center text-[13px] text-muted">
                <span>{t('settings.experimental.contextRewrite.errors.unavailable')}</span>
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  onClick={() => setRefreshNonce((nonce) => nonce + 1)}
                >
                  {t('common.retry')}
                </Button>
              </div>
            ) : sessions.length === 0 ? (
              <p className="px-4 py-10 text-center text-[13px] text-muted">
                {debouncedQuery
                  ? t('settings.experimental.contextRewrite.pickerEmptySearch')
                  : t('settings.experimental.contextRewrite.pickerEmpty')}
              </p>
            ) : (
              <ul className="divide-y divide-border" data-context-session-list="">
                {sessions.map((entry) => {
                  const isRunning = entry.agent_status === 'running';
                  const title = resolveSessionDisplayTitle({
                    sessionId: entry.id,
                    title: entry.title,
                    botForSession,
                    botDisplayName,
                    fallback: t('settings.experimental.contextRewrite.sessionFallbackTitle', {
                      suffix: entry.id.slice(-6),
                    }),
                  });
                  const subLabel =
                    entry.kind === 'bot'
                      ? t('settings.experimental.contextRewrite.pickerKindBot')
                      : entry.scope_label || entry.platform || entry.agent_name || entry.id;
                  return (
                    <li key={entry.id}>
                      <button
                        type="button"
                        data-context-session-row={entry.id}
                        disabled={isRunning}
                        onClick={() => {
                          if (!isRunning) {
                            void navigate(
                              `/settings/experimental/source-filter/context/${encodeURIComponent(entry.id)}`,
                            );
                          }
                        }}
                        className={clsx(
                          'flex w-full items-center gap-3 px-4 py-3 text-left transition-colors',
                          isRunning
                            ? 'cursor-not-allowed bg-surface-wash/40 opacity-65'
                            : 'hover:bg-surface-wash',
                        )}
                      >
                        <span
                          aria-hidden="true"
                          className={clsx(
                            'size-2 shrink-0 rounded-full',
                            isRunning ? 'bg-mint shadow-glow-dot-mint' : 'bg-foreground/25',
                          )}
                        />
                        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                          <span className="flex flex-wrap items-center gap-2">
                            <span className="truncate text-[13.5px] font-semibold text-foreground">
                              {title}
                            </span>
                            {entry.context_edited && (
                              <Badge variant="warning" className="px-1.5 py-0 text-2xs">
                                <Pencil className="size-2.5" aria-hidden="true" />
                                {t('chat.contextEditedBadge')}
                              </Badge>
                            )}
                            {isRunning && (
                              <Badge variant="secondary" className="px-1.5 py-0 text-2xs">
                                {t('settings.experimental.contextRewrite.pickerRunningDisabled')}
                              </Badge>
                            )}
                          </span>
                          <span className="truncate text-[12px] text-muted">{subLabel}</span>
                        </span>
                        {!isRunning && (
                          <ChevronRight className="size-4 shrink-0 text-muted" aria-hidden="true" />
                        )}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}

            {nextPage !== null && (
              <div className="border-t border-border px-4 py-3 text-center">
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  disabled={loadingMore || loading}
                  onClick={() => void handleLoadMore()}
                >
                  {loadingMore && <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />}
                  {t('settings.experimental.contextRewrite.loadMore')}
                </Button>
              </div>
            )}
          </div>
        )}
      </SettingsPageShell>
    </div>
  );
};
