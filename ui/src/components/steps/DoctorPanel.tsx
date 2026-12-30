import type { TranslationKey } from '@/i18n/types';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle,
  Copy,
  FileText,
  RefreshCw,
  XCircle,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import clsx from 'clsx';

import { useApi } from '../../context/ApiContext';
import { isAuthorizationRefusal } from '../../lib/apiClient/authRefusal';
import { useToast } from '../../context/ToastContext';
import { copyTextToClipboard } from '../../lib/utils';
import { Button } from '../ui/button';

interface DoctorPanelProps {
  isPage?: boolean;
  logsPath?: string;
  titleKey?: TranslationKey;
}

type CheckStatus = 'pass' | 'warn' | 'fail';

const STATUS_TONE: Record<
  CheckStatus,
  { row: string; icon: string; text: string; iconNode: React.ReactNode }
> = {
  pass: {
    row: '',
    icon: 'text-mint-ink',
    text: 'text-foreground',
    iconNode: <CheckCircle className="size-4" />,
  },
  warn: {
    row: 'bg-gold/[0.05]',
    icon: 'text-gold-ink',
    text: 'text-gold-ink font-semibold',
    iconNode: <AlertTriangle className="size-4" />,
  },
  fail: {
    row: 'bg-destructive/[0.06]',
    icon: 'text-destructive-ink',
    text: 'text-destructive-ink font-semibold',
    iconNode: <XCircle className="size-4" />,
  },
};

// ui/design: settings/diagnostics/issues.
// diagHero: cornerRadius 14, fill --surface-2, mint stroke 33%, blur 32 y16 spread -8 #5BFFA014.
// diagPulse: 42×42 mint-soft circle with blur 16 #5BFFA070 spread -4 glow.
// diagG: cornerRadius 12, fill --background, stroke --border. Item rows [10, 20].
export const DoctorPanel: React.FC<DoctorPanelProps> = ({
  isPage,
  logsPath = '/doctor/logs',
  titleKey = 'doctor.title',
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const [loadingMode, setLoadingMode] = useState<'fast' | 'deep' | null>('fast');
  const [results, setResults] = useState<any>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const runSeqRef = useRef(0);

  const readDoctor = useCallback(async (deep = false) => {
    const seq = (runSeqRef.current += 1);
    try {
      const res = await api.doctor({ deep, quiet: true });
      if (seq !== runSeqRef.current) return;
      if (!res || typeof res !== 'object' || !Array.isArray(res.groups)) {
        throw new Error('Invalid doctor response');
      }
      setResults(res);
      setLoadFailed(false);
    } catch (err) {
      if (seq !== runSeqRef.current) return;
      if (isAuthorizationRefusal(err)) {
        setResults(null);
      }
      setLoadFailed(true);
    } finally {
      if (seq === runSeqRef.current) setLoadingMode(null);
    }
  }, [api]);

  const runDoctor = useCallback(async (deep = false) => {
    setLoadingMode(deep ? 'deep' : 'fast');
    setLoadFailed(false);
    await readDoctor(deep);
  }, [readDoctor]);

  useEffect(() => {
    void readDoctor(false);
  }, [readDoctor]);

  const copyReport = async () => {
    if (!results) return;
    const copied = await copyTextToClipboard(JSON.stringify(results, null, 2));
    if (!copied) {
      showToast(t('common.copyFailed'), 'error');
    }
  };

  const copyAction = async (command: string) => {
    const copied = await copyTextToClipboard(command);
    showToast(copied ? t('common.copied') : t('common.copyFailed'), copied ? 'success' : 'error');
  };

  const summary = results?.summary || { pass: 0, warn: 0, fail: 0 };
  const totalChecks = (summary.pass || 0) + (summary.warn || 0) + (summary.fail || 0);

  return (
    <div className={clsx('flex w-full flex-col gap-5', isPage && 'h-full')}>
      {/* diagHero */}
      <div className="flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-edge bg-surface-2 px-6 py-5 shadow-elevation-0">
        <div className="flex min-w-0 items-center gap-3.5">
          <div className="flex size-[42px] shrink-0 items-center justify-center rounded-full border border-mint/35 bg-mint/[0.08] text-mint-ink shadow-decor-sm-mint">
            <Activity className="size-5 text-mint-ink" strokeWidth={2.25} />
          </div>
          <div className="flex min-w-0 flex-col gap-0.5">
            <h2 className="text-[16px] font-semibold tracking-[-0.2px] text-foreground">
              {t(titleKey)}
            </h2>
            <p className="text-[12px] text-muted">
              {results ? (
                <>
                  {results.ok
                    ? t('dashboard.metricHealthHealthy')
                    : t('dashboard.metricHealthIssues')}
                  {totalChecks > 0 && ` · ${summary.pass}/${totalChecks}`}
                </>
              ) : loadFailed ? (
                t('waits.loadErrorInitial')
              ) : (
                t('common.loading')
              )}
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Link
            to={logsPath}
            className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-edge px-3 text-[12px] font-medium text-foreground transition bg-field hover:bg-field-hover active:bg-field-hover"
          >
            <FileText className="size-3.5" />
            {t('common.viewLogs')}
          </Link>
          {results && (
            <Button
              type="button"
              variant="secondary"
              size="xs"
              onClick={() => void copyReport()}
            >
              <Copy className="size-3.5" />
              {t('doctor.copyReport')}
            </Button>
          )}
          <Button
            type="button"
            variant="secondary"
            size="xs"
            onClick={() => void runDoctor(true)}
            disabled={loadingMode !== null}
          >
            <RefreshCw
              className={clsx('size-3.5', loadingMode === 'deep' && 'animate-spin')}
              strokeWidth={2.5}
            />
            {t('doctor.runDeepChecks')}
          </Button>
          <Button
            type="button"
            variant="brand"
            size="xs"
            onClick={() => void runDoctor(false)}
            disabled={loadingMode !== null}
          >
            <RefreshCw
              className={clsx('size-3.5', loadingMode === 'fast' && 'animate-spin')}
              strokeWidth={2.5}
            />
            {t('doctor.runChecks')}
          </Button>
        </div>
      </div>

      {results && loadFailed && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
        >
          <span>{t('waits.loadError')}</span>
          <Button type="button" variant="outline" size="xs" onClick={() => void runDoctor(false)} disabled={loadingMode !== null}>
            {t('common.retry')}
          </Button>
        </div>
      )}

      {!results && loadFailed && loadingMode === null && (
        <div
          role="alert"
          className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface px-6 py-10 text-center"
        >
          <span className="text-[13px] text-muted">{t('waits.loadErrorInitial')}</span>
          <Button type="button" variant="outline" size="xs" onClick={() => void runDoctor(false)}>
            {t('common.retry')}
          </Button>
        </div>
      )}

      {results && (
        <div className="flex flex-col gap-4">
          {/* Summary stat strip */}
          <div className="grid grid-cols-3 gap-3">
            <SummaryTile
              tone="success"
              label={t('doctor.passed')}
              value={summary.pass || 0}
              icon={<CheckCircle className="size-4" />}
            />
            <SummaryTile
              tone="warning"
              label={t('doctor.warnings')}
              value={summary.warn || 0}
              icon={<AlertTriangle className="size-4" />}
            />
            <SummaryTile
              tone="danger"
              label={t('doctor.failed')}
              value={summary.fail || 0}
              icon={<XCircle className="size-4" />}
            />
          </div>

          {results.groups?.map((group: any, index: number) => {
            const groupTotal = group.items?.length || 0;
            const groupPass = (group.items || []).filter((i: any) => i.status === 'pass').length;
            return (
              <div
                key={index}
                className="flex flex-col overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0"
              >
                <div className="flex items-center justify-between gap-4 border-b border-border px-5 py-3.5">
                  <h3 className="font-mono text-[11px] font-bold uppercase tracking-[0.16em] text-muted">
                    {group.name}
                  </h3>
                  <span
                    className={clsx(
                      'font-mono text-[10px] font-bold',
                      groupPass === groupTotal ? 'text-mint-ink' : 'text-gold-ink'
                    )}
                  >
                    {groupPass} / {groupTotal}
                  </span>
                </div>
                <div className="flex flex-col">
                  {group.items.map((item: any, j: number) => {
                    const tone = STATUS_TONE[(item.status as CheckStatus) || 'pass'];
                    return (
                      <div
                        key={j}
                        className={clsx(
                          'flex items-start gap-3 border-b border-border px-5 py-2.5 last:border-b-0',
                          tone.row
                        )}
                      >
                        <div className={clsx('mt-0.5 shrink-0', tone.icon)}>{tone.iconNode}</div>
                        <div className="flex min-w-0 flex-1 flex-col gap-1">
                          <div className={clsx('text-[12px]', tone.text)}>{item.message}</div>
                          {item.action && item.copy_action ? (
                            <div className="flex items-center gap-2">
                              <code className="break-all text-xs text-cyan-ink">{item.action}</code>
                              <Button variant="ghost" size="2xs" aria-label={t('common.copy')} onClick={() => void copyAction(item.action)}>
                                <Copy />
                              </Button>
                            </div>
                          ) : item.action && (
                            <div className="cursor-pointer text-[11px] text-cyan-ink underline-offset-2 hover:underline">
                              {item.action}
                            </div>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

const SummaryTile: React.FC<{
  tone: 'success' | 'warning' | 'danger';
  label: string;
  value: number;
  icon: React.ReactNode;
}> = ({ tone, label, value, icon }) => {
  const cfg = {
    success: 'border-mint/30 bg-mint/[0.06] text-mint-ink',
    warning: 'border-gold/30 bg-gold/[0.06] text-gold-ink',
    danger: 'border-destructive/30 bg-destructive/[0.06] text-destructive-ink',
  }[tone];
  return (
    <div className={clsx('flex items-center gap-3 rounded-xl border px-4 py-3', cfg)}>
      <div className="shrink-0">{icon}</div>
      <div className="flex min-w-0 flex-col">
        <div className="text-[20px] font-bold leading-none tracking-[-0.3px]">{value}</div>
        <div className="text-[11px] font-medium uppercase tracking-[0.12em] opacity-80">
          {label}
        </div>
      </div>
    </div>
  );
};
