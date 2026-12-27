import { useEffect, useMemo, useRef, useState } from 'react';
import { Check, Compass, Loader2, Plus, Star } from 'lucide-react';
import { GithubIcon } from '@/components/visual/GithubIcon';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { ApiError, useApi } from '../../../context/ApiContext';
import type { SkillScope, SkillSearchItem } from '../../../context/ApiContext';
import { isAuthorizationRefusal } from '../../../lib/apiClient/authRefusal';
import { useToast } from '../../../context/ToastContext';
import { AiScoreBadge } from './QualityMeter';
import { Button } from '../../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../../ui/dialog';
import { SearchBox } from '../../ui/search-box';
import { errorMessage } from '@/lib/errorMessage';

export interface BrowseRegistryDialogProps {
  scope: SkillScope;
  projectId?: string;
  installedNames: Set<string>;
  onClose: () => void;
  onInstalled: () => void;
}

/** Search the askill.sh registry (askill find) and install results. */
export function BrowseRegistryDialog({ scope, projectId, installedNames, onClose, onInstalled }: BrowseRegistryDialogProps) {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<SkillSearchItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [retryNonce, setRetryNonce] = useState(0);
  const loadedQueryRef = useRef<string | null>(null);
  const [tag, setTag] = useState<string | null>(null);
  const [installing, setInstalling] = useState<string | null>(null);

  // Debounced registry search; an empty query lists popular skills.
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setLoadFailed(false);
    const handle = window.setTimeout(async () => {
      try {
        const res = await api.findSkills(query);
        if (cancelled) return;
        if (res?.ok && Array.isArray(res.skills)) {
          setResults(res.skills);
          loadedQueryRef.current = query;
          setLoaded(true);
          setLoadFailed(false);
        } else {
          if (loadedQueryRef.current !== query) {
            setResults([]);
            setTag(null);
            setLoaded(false);
          }
          setLoadFailed(true);
        }
      } catch (err) {
        if (cancelled) return;
        if (isAuthorizationRefusal(err) || loadedQueryRef.current !== query) {
          setResults([]);
          setTag(null);
          loadedQueryRef.current = null;
          setLoaded(false);
        }
        setLoadFailed(true);
      } finally {
        if (!cancelled) setLoading(false);
      }
    }, 250);
    return () => {
      cancelled = true;
      window.clearTimeout(handle);
    };
  }, [api, query, retryNonce]);

  const tags = useMemo(() => {
    const counts = new Map<string, number>();
    for (const skill of results) for (const tg of skill.tags ?? []) counts.set(tg, (counts.get(tg) ?? 0) + 1);
    return [...counts.entries()].sort((a, b) => b[1] - a[1]).slice(0, 6).map(([name]) => name);
  }, [results]);

  const shown = tag ? results.filter((s) => (s.tags ?? []).includes(tag)) : results;

  const install = async (item: SkillSearchItem) => {
    setInstalling(item.installSource);
    try {
      const res = await api.addSkill({ source: item.installSource, scope, projectId, all: false });
      if (res.ok) {
        showToast(t('skills.addSuccess', { count: 1 }), 'success');
        onInstalled();
      } else {
        showToast(res.error?.message ?? t('skills.addSkill'), 'error');
      }
    } catch (err) {
      if (!(err instanceof ApiError)) showToast(errorMessage(err) ?? String(err), 'error');
    } finally {
      setInstalling(null);
    }
  };

  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent
        closeLabel={t('common.close')}
        // A card near the top on a phone, not a bottom sheet: it grows in place.
        mobilePresentation="card"
        className="max-w-[760px] w-[calc(100vw-2rem)] gap-0 overflow-y-auto overflow-x-hidden rounded-2xl p-0 sm:w-[calc(100vw-5rem)] md:top-10 md:max-h-[calc(100dvh-5rem)] md:translate-y-0 max-md:bottom-auto max-md:left-1/2 max-md:right-auto max-md:top-4 max-md:w-[calc(100vw-2rem)] max-md:max-w-none max-md:max-h-[calc(100dvh-2rem)] max-md:translate-x-[-50%] max-md:translate-y-0 max-md:rounded-2xl max-md:p-0 max-md:pb-0"
      >
        <div className="flex min-w-0 items-center gap-3 border-b border-border px-5 py-4">
          <span className="flex size-[34px] shrink-0 items-center justify-center rounded-[9px] border border-cyan/40 bg-cyan-soft text-cyan-ink">
            <Compass className="size-[17px]" />
          </span>
          <div className="flex min-w-0 flex-1 flex-col">
            <DialogTitle className="break-words p-0 text-[16px] font-bold text-foreground [overflow-wrap:anywhere]">{t('skills.browse.title')}</DialogTitle>
            <DialogDescription className="break-words text-[11px] text-muted [overflow-wrap:anywhere]">{t('skills.browse.subtitle')}</DialogDescription>
          </div>
        </div>

        <div className="flex flex-col gap-3.5 p-5">
          <SearchBox
            autoFocus
            value={query}
            onValueChange={setQuery}
            placeholder={t('skills.browse.searchPlaceholder')}
            trailing={
              loading ? (
                <Loader2 className="size-3.5 animate-spin text-muted" />
              ) : loaded ? (
                <span className="font-mono text-[10.5px] text-muted">{t('skills.browse.resultsCount', { count: results.length })}</span>
              ) : null
            }
          />

          {loaded && loadFailed ? (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
            >
              <span>{t('waits.loadError')}</span>
              <Button type="button" variant="outline" size="xs" onClick={() => setRetryNonce((n) => n + 1)} disabled={loading}>
                {t('common.retry')}
              </Button>
            </div>
          ) : null}

          {tags.length > 0 ? (
            <div className="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                onClick={() => setTag(null)}
                className={clsx(
                  'rounded-full border px-2.5 py-1 text-[11.5px] transition',
                  tag === null ? 'border-mint/40 bg-mint-soft font-semibold text-mint-ink' : 'border-edge text-muted hover:text-foreground bg-field',
                )}
              >
                {t('skills.browse.tagAll')}
              </button>
              {tags.map((tg) => (
                <button
                  key={tg}
                  type="button"
                  onClick={() => setTag(tg)}
                  className={clsx(
                    'rounded-full border px-2.5 py-1 text-[11.5px] transition',
                    tag === tg ? 'border-mint/40 bg-mint-soft font-semibold text-mint-ink' : 'border-edge text-muted hover:text-foreground bg-field',
                  )}
                >
                  {tg}
                </button>
              ))}
            </div>
          ) : null}

          <div className="flex max-h-[420px] flex-col gap-2.5 overflow-y-auto p-px">
            {!loaded && loading ? (
              <div className="flex items-center justify-center gap-2 rounded-xl border border-dashed border-border px-4 py-10 text-[12px] text-muted">
                <Loader2 className="size-4 animate-spin" />
                <span>{t('common.loading')}</span>
              </div>
            ) : !loaded && loadFailed ? (
              <div
                role="alert"
                className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border px-4 py-10 text-center text-[12px] text-muted"
              >
                <span>{t('waits.loadErrorInitial')}</span>
                <Button type="button" variant="outline" size="xs" onClick={() => setRetryNonce((n) => n + 1)}>
                  {t('common.retry')}
                </Button>
              </div>
            ) : loaded && shown.length === 0 && !loading ? (
              <div className="rounded-xl border border-dashed border-border px-4 py-10 text-center text-[12px] text-muted">
                {t('skills.browse.empty')}
              </div>
            ) : null}
            {shown.map((item) => {
              const installed = installedNames.has(item.name);
              const isInstalling = installing === item.installSource;
              return (
                <div key={String(item.id)} className="flex items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3.5 shadow-elevation-0">
                  <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="min-w-0 break-words text-[14px] font-semibold text-foreground [overflow-wrap:anywhere]">{item.name}</span>
                      <AiScoreBadge score={item.aiScore} />
                      <GithubIcon className="size-3 text-muted" />
                      <span className="min-w-0 break-all font-mono text-[10px] text-muted">
                        {item.owner}
                        {item.repo ? `/${item.repo}` : ''}
                      </span>
                    </div>
                    <div className="line-clamp-2 text-[11.5px] text-muted">{item.description}</div>
                    <div className="flex flex-wrap items-center gap-2 font-mono text-[10px] text-muted">
                      {(item.tags ?? []).slice(0, 3).map((tg) => (
                        <span key={tg} className="max-w-full break-all rounded border border-edge bg-surface-3 px-1.5 py-0.5 shadow-elevation-0">
                          {tg}
                        </span>
                      ))}
                      {typeof item.stars === 'number' ? (
                        <span className="flex items-center gap-1">
                          <Star className="size-3 text-gold-ink" />
                          {item.stars}
                        </span>
                      ) : null}
                    </div>
                  </div>
                  {installed ? (
                    <span className="flex shrink-0 items-center gap-1.5 rounded-lg border border-edge bg-surface-3 px-3 py-2 text-[12px] font-medium text-muted shadow-elevation-0">
                      <Check className="size-3.5 text-mint-ink" />
                      {t('skills.browse.installed')}
                    </span>
                  ) : (
                    <button
                      type="button"
                      // Any install in flight disables all Add buttons — askill
                      // installs share one lock file and races drop entries.
                      disabled={installing !== null}
                      onClick={() => install(item)}
                      className="flex shrink-0 items-center gap-1.5 rounded-lg border border-mint/40 bg-mint-soft px-3.5 py-2 text-[12px] font-semibold text-mint-ink transition hover:brightness-110 disabled:opacity-60"
                    >
                      {isInstalling ? <Loader2 className="size-3.5 animate-spin" /> : <Plus className="size-3.5" />}
                      {t('skills.browse.add')}
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        </div>

        <div className="flex items-center justify-between gap-3 border-t border-border bg-surface-3 px-5 py-3.5">
          <span className="font-mono text-[10.5px] text-muted">
            {loaded ? t('skills.browse.showing', { shown: shown.length, total: results.length }) : null}
          </span>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-edge px-4 py-2 text-[12px] font-medium text-foreground transition bg-field hover:bg-field-hover active:bg-field-hover"
          >
            {t('skills.browse.done')}
          </button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
