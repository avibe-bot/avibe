import type { TranslationKey } from '@/i18n/types';
import React, { useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowDown,
  FileText,
  Filter,
  Pause,
  Play,
  RefreshCw,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { useApi, type LogEntry, type LogSource } from '../../context/ApiContext';
import { isAuthorizationRefusal } from '../../lib/apiClient/authRefusal';
import { startVisibleTicker } from '../../lib/useVisibleNow';
import { Button } from '../ui/button';
import { SearchBox } from '../ui/search-box';
import { Select } from '../ui/select';

type LogLevel = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'ALL';

const LOG_PAGE_SIZE = 200;
const LOG_AUTO_REFRESH_MS = 5000;

interface ParsedLogEntry {
  log: LogEntry;
  location?: string;
  content: string;
  searchMessage: string;
  searchLogger: string;
}

const LEVEL_PILL: Record<string, string> = {
  DEBUG: 'border-edge bg-field text-muted',
  INFO: 'border-cyan/30 bg-cyan/[0.08] text-cyan-ink',
  WARNING: 'border-gold/30 bg-gold/[0.08] text-gold-ink',
  ERROR: 'border-destructive/30 bg-destructive/[0.08] text-destructive-ink',
};

const parseLogMessage = (message: string): { location?: string; content: string } => {
  const match = message.match(/^\[([^\]]+)\]\s*-?\s*(.*)$/s);
  if (match) return { location: match[1], content: match[2] };
  return { content: message };
};

interface LogsPanelProps {
  titleKey?: TranslationKey;
  compactHeader?: boolean;
}

export const LogsPanel: React.FC<LogsPanelProps> = ({
  titleKey = 'logs.title',
  compactHeader = false,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [logsBatch, setLogsBatch] = useState(0);
  const [sources, setSources] = useState<LogSource[]>([]);
  const [selectedSource, setSelectedSource] = useState('all');
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [logsTotal, setLogsTotal] = useState(0);
  const [searchQuery, setSearchQuery] = useState('');
  const deferredSearchQuery = useDeferredValue(searchQuery);
  const [levelFilter, setLevelFilter] = useState<LogLevel>('ALL');
  const [pageWindow, setPageWindow] = useState<{ key: string; count: number }>({
    key: '',
    count: LOG_PAGE_SIZE,
  });
  const [autoRefresh, setAutoRefresh] = useState(false);
  const logsContainerRef = useRef<HTMLDivElement>(null);
  const loadSeqRef = useRef(0);
  const inFlightRef = useRef(false);

  const readLogs = useCallback(async (source: string) => {
    const seq = (loadSeqRef.current += 1);
    inFlightRef.current = true;
    try {
      const res = await api.getLogs(2000, source);
      if (seq !== loadSeqRef.current) return;
      if (!res || !Array.isArray(res.logs)) {
        throw new Error('Invalid logs response');
      }
      setLogs(res.logs);
      setLogsBatch((n) => n + 1);
      setLogsTotal(typeof res.total === 'number' ? res.total : res.logs.length);
      setSources(Array.isArray(res.sources) ? res.sources : []);
      if (typeof res.source === 'string') setSelectedSource(res.source);
      setLoaded(true);
      setLoadFailed(false);
    } catch (err) {
      if (seq !== loadSeqRef.current) return;
      if (isAuthorizationRefusal(err)) {
        setLogs([]);
        setSources([]);
        setLogsTotal(0);
        setLoaded(false);
      }
      setLoadFailed(true);
    } finally {
      if (seq === loadSeqRef.current) {
        inFlightRef.current = false;
        setLoading(false);
      }
    }
  }, [api]);

  const loadLogs = useCallback(async (source = selectedSource) => {
    setLoading(true);
    setLoadFailed(false);
    await readLogs(source);
  }, [readLogs, selectedSource]);

  useEffect(() => {
    void readLogs('all');
  }, [readLogs]);

  useEffect(() => {
    if (!autoRefresh) return undefined;
    let skipInitial = true;
    const stop = startVisibleTicker(() => {
      if (skipInitial || inFlightRef.current) return;
      void readLogs(selectedSource);
    }, LOG_AUTO_REFRESH_MS);
    skipInitial = false;
    return stop;
  }, [autoRefresh, readLogs, selectedSource]);

  useEffect(() => {
    if (logsContainerRef.current) {
      logsContainerRef.current.scrollTop = 0;
    }
  }, [logs]);

  const filterKey = `${logsBatch}:${levelFilter}:${deferredSearchQuery}`;
  const visibleCount = pageWindow.key === filterKey ? pageWindow.count : LOG_PAGE_SIZE;

  // Pre-parse message locations and lowercase search keys once per fetched batch
  // in newest-first order so keystrokes never re-run 2,000 regexes or re-reverse.
  const parsedLogs = useMemo<ParsedLogEntry[]>(() => {
    const newestFirst: ParsedLogEntry[] = new Array(logs.length);
    for (let i = 0; i < logs.length; i++) {
      const log = logs[logs.length - 1 - i];
      const { location, content } = parseLogMessage(log.message);
      newestFirst[i] = {
        log,
        location,
        content,
        searchMessage: log.message.toLowerCase(),
        searchLogger: log.logger.toLowerCase(),
      };
    }
    return newestFirst;
  }, [logs]);

  const filteredLogs = useMemo(() => {
    const queryLower = deferredSearchQuery.toLowerCase();
    return parsedLogs.filter(({ log, searchMessage, searchLogger }) => {
      const matchesLevel = levelFilter === 'ALL' || log.level === levelFilter;
      if (!matchesLevel) return false;
      if (!deferredSearchQuery) return true;
      return (
        searchMessage.includes(queryLower) ||
        searchLogger.includes(queryLower) ||
        log.timestamp.includes(deferredSearchQuery)
      );
    });
  }, [parsedLogs, levelFilter, deferredSearchQuery]);

  const visibleLogs = useMemo(
    () => filteredLogs.slice(0, visibleCount),
    [filteredLogs, visibleCount],
  );
  const hasMoreVisible = visibleCount < filteredLogs.length;

  const showMoreLogs = useCallback(() => {
    setPageWindow((prev) => {
      const current = prev.key === filterKey ? prev.count : LOG_PAGE_SIZE;
      return { key: filterKey, count: Math.min(filteredLogs.length, current + LOG_PAGE_SIZE) };
    });
  }, [filterKey, filteredLogs.length]);

  const handleLogsScroll = useCallback((event: React.UIEvent<HTMLDivElement>) => {
    if (!hasMoreVisible) return;
    const el = event.currentTarget;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 300) {
      showMoreLogs();
    }
  }, [hasMoreVisible, showMoreLogs]);

  const levelCounts = useMemo(() => {
    const counts: Record<string, number> = { DEBUG: 0, INFO: 0, WARNING: 0, ERROR: 0 };
    logs.forEach((log) => {
      if (counts[log.level] !== undefined) counts[log.level]++;
    });
    return counts;
  }, [logs]);

  const selectedSourceMeta = useMemo(
    () => sources.find((source) => source.key === selectedSource) ?? null,
    [selectedSource, sources]
  );

  const getSourceLabel = (sourceKey: string) => {
    switch (sourceKey) {
      case 'all':
        return t('logs.sources.all');
      case 'service':
        return t('logs.sources.service');
      case 'service_stdout':
        return t('logs.sources.serviceStdout');
      case 'service_stderr':
        return t('logs.sources.serviceStderr');
      case 'ui_stdout':
        return t('logs.sources.uiStdout');
      case 'ui_stderr':
        return t('logs.sources.uiStderr');
      default:
        return sourceKey;
    }
  };

  const scrollToTop = () => {
    if (logsContainerRef.current) logsContainerRef.current.scrollTop = 0;
  };

  return (
    <div className="flex h-full flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        {!compactHeader && (
          <h2 className="inline-flex items-center gap-2 text-[24px] font-bold tracking-[-0.3px] text-foreground">
            <FileText className="size-5 text-cyan-ink" />
            {t(titleKey)}
          </h2>
        )}
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => setAutoRefresh(!autoRefresh)}
            className={clsx(
              'inline-flex h-9 items-center gap-1.5 rounded-lg border px-3 text-[12px] font-medium transition',
              autoRefresh
                ? 'border-cyan/40 bg-cyan/[0.08] text-cyan-ink'
                : 'border-edge text-foreground bg-field hover:bg-field-hover'
            )}
          >
            {autoRefresh ? <Pause className="size-3.5" /> : <Play className="size-3.5" />}
            {autoRefresh ? t('logs.autoRefreshOn') : t('logs.autoRefresh')}
          </button>
          <Button
            type="button"
            variant="brand"
            size="xs"
            className="h-9"
            onClick={() => void loadLogs(selectedSource)}
            disabled={loading}
          >
            <RefreshCw className={clsx('size-3.5', loading && 'animate-spin')} strokeWidth={2.5} />
            {t('common.refresh')}
          </Button>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <SearchBox
          placeholder={t('logs.searchPlaceholder')}
          value={searchQuery}
          onValueChange={setSearchQuery}
          className="min-w-[220px] flex-1"
        />
        <div className="flex items-center gap-2">
          <Filter className="size-3.5 text-muted" />
          <Select
            value={levelFilter}
            onChange={(e) => setLevelFilter(e.target.value as LogLevel)}
            className="text-[12px]"
            wrapperClassName="w-auto"
          >
            <option value="ALL">{t('logs.allLevels')}</option>
            <option value="ERROR">{loaded ? `${t('logs.error')} (${levelCounts.ERROR})` : t('logs.error')}</option>
            <option value="WARNING">{loaded ? `${t('logs.warning')} (${levelCounts.WARNING})` : t('logs.warning')}</option>
            <option value="INFO">{loaded ? `${t('logs.info')} (${levelCounts.INFO})` : t('logs.info')}</option>
            <option value="DEBUG">{loaded ? `${t('logs.debug')} (${levelCounts.DEBUG})` : t('logs.debug')}</option>
          </Select>
        </div>
      </div>

      {sources.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {sources.map((source) => (
            <button
              key={source.key}
              type="button"
              onClick={() => void loadLogs(source.key)}
              className={clsx(
                'inline-flex h-7 items-center gap-1 rounded-full border px-3 text-[11px] font-medium transition-colors',
                selectedSource === source.key
                  ? 'border-mint/35 bg-mint/[0.08] text-mint-ink'
                  : 'border-edge text-muted hover:text-foreground bg-field'
              )}
            >
              {getSourceLabel(source.key)}
              {source.total > 0 && (
                <span className="font-mono text-[10px] opacity-70">{source.total}</span>
              )}
            </button>
          ))}
        </div>
      )}

      <div className="flex flex-wrap gap-1.5">
        {(['ALL', 'ERROR', 'WARNING', 'INFO', 'DEBUG'] as LogLevel[]).map((level) => (
          <button
            key={level}
            type="button"
            onClick={() => setLevelFilter(level)}
            className={clsx(
              'inline-flex h-7 items-center gap-1 rounded-full border px-3 text-[11px] font-medium transition-colors',
              levelFilter === level
                ? 'border-cyan/40 bg-cyan/[0.08] text-cyan-ink'
                : 'border-edge text-muted hover:text-foreground bg-field'
            )}
          >
            {level === 'ALL' ? t('logs.all') : level}
            {loaded && level !== 'ALL' && (
              <span className="font-mono text-[10px] opacity-70">{levelCounts[level]}</span>
            )}
          </button>
        ))}
      </div>

      {loaded && loadFailed && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
        >
          <span>{t('waits.loadError')}</span>
          <Button type="button" variant="outline" size="xs" onClick={() => void loadLogs(selectedSource)} disabled={loading}>
            {t('common.retry')}
          </Button>
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-border bg-foreground/[0.02] px-4 py-2.5">
          <span className="font-mono text-[11px] font-medium text-muted">
            {loaded && (
              <>
                {t('logs.entriesCount', { filtered: filteredLogs.length, total: logs.length })}
                {logsTotal > logs.length && ` · ${t('logs.totalInFile', { total: logsTotal })}`}
              </>
            )}
          </span>
          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={scrollToTop}
              className="inline-flex items-center gap-1 text-[11px] font-medium text-cyan-ink transition hover:text-cyan-ink/80"
            >
              <ArrowDown className="size-3" /> {t('logs.jumpToLatest')}
            </button>
            <code className="rounded border border-edge bg-surface px-2 py-0.5 font-mono text-[10px] text-muted shadow-elevation-0">
              {selectedSourceMeta?.path || t('logs.allFiles')}
            </code>
          </div>
        </div>

        {!loaded && loading ? (
          <div className="flex flex-1 items-center justify-center p-8 text-[12px] text-muted">
            <div className="flex flex-col items-center gap-2">
              <RefreshCw className="size-5 animate-spin" />
              {t('logs.loadingLogs')}
            </div>
          </div>
        ) : !loaded && loadFailed ? (
          <div role="alert" className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-center text-[12px] text-muted">
            <span>{t('waits.loadErrorInitial')}</span>
            <Button type="button" variant="outline" size="xs" onClick={() => void loadLogs(selectedSource)}>
              {t('common.retry')}
            </Button>
          </div>
        ) : filteredLogs.length === 0 ? (
          <div className="flex flex-1 items-center justify-center p-8 text-[12px] text-muted">
            {logs.length === 0 ? t('logs.noLogsAvailable') : t('logs.noLogsMatch')}
          </div>
        ) : (
          <div
            ref={logsContainerRef}
            onScroll={handleLogsScroll}
            className="flex-1 divide-y divide-border overflow-y-auto"
            style={{ minHeight: '500px', maxHeight: 'calc(100vh - 380px)' }}
          >
            {visibleLogs.map(({ log, location, content }, i) => (
              <div
                key={i}
                className={clsx(
                  'px-4 py-2.5 transition-colors hover:bg-wash',
                  log.level === 'ERROR' && 'bg-destructive/[0.04]',
                  log.level === 'WARNING' && 'bg-gold/[0.04]'
                )}
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-[10px] text-muted">{log.timestamp}</span>
                  <span
                    className={clsx(
                      'inline-block min-w-[60px] rounded border px-1.5 py-0.5 text-center font-mono text-[10px] font-bold',
                      LEVEL_PILL[log.level] || LEVEL_PILL.INFO
                    )}
                  >
                    {log.level}
                  </span>
                  <span
                    className="max-w-[220px] truncate font-mono text-[10px] text-muted"
                    title={log.logger}
                  >
                    {log.logger}
                  </span>
                  <span className="font-mono text-[10px] text-muted/70">
                    {getSourceLabel(log.source)}
                  </span>
                  {location && (
                    <span className="font-mono text-[10px] text-muted/70">[{location}]</span>
                  )}
                </div>
                <div
                  className={clsx(
                    'mt-1.5 whitespace-pre-wrap break-words font-mono text-[12px] leading-relaxed',
                    log.level === 'ERROR'
                      ? 'text-destructive-ink'
                      : log.level === 'WARNING'
                        ? 'text-gold-ink'
                        : 'text-foreground'
                  )}
                >
                  {content}
                </div>
              </div>
            ))}
            {hasMoreVisible && (
              <div className="flex justify-center px-4 py-3">
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  onClick={showMoreLogs}
                >
                  {t('projects.loadMore')}
                </Button>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
};
