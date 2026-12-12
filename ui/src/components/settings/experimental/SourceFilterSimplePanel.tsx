// Simple-mode configuration panel for Settings › Experimental › Information cocoon.
// Covers tools (including conditional x_search), Vibey model + effort picker,
// rewrite prompt (<=2000 chars + fixed rules disclosure), failure policy,
// rewrite log summary row, sticky save bar with field-specific 400 error mapping,
// timing note, and honest non-lock limit.
import React, { useMemo, useState } from 'react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  FileText,
  Info,
  Loader2,
  Shield,
  Trash2,
} from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { SettingsPanel } from '../SettingsPrimitives';
import {
  formatRewriteLogBytes,
  isSimpleConfigReady,
  SOURCE_FILTER_PROMPT_MAX_LENGTH,
  type SourceFilterFailurePolicy,
  type SourceFilterSimpleConfig,
  type SourceFilterSimpleTool,
  type SourceFilterStatus,
} from './sourceFilterApi';
import { SourceFilterModelPicker } from './SourceFilterModelPicker';
import { mapSourceFilterError } from './sourceFilterFormat';

const BASE_TOOLS: readonly SourceFilterSimpleTool[] = ['web_search', 'web_fetch', 'read', 'bash'];
const ALL_TOOLS_WITH_X: readonly SourceFilterSimpleTool[] = ['web_search', 'web_fetch', 'x_search', 'read', 'bash'];

function sameSimpleConfig(a: SourceFilterSimpleConfig, b: SourceFilterSimpleConfig): boolean {
  if (a.model !== b.model || a.effort !== b.effort || a.prompt !== b.prompt || a.on_failure !== b.on_failure) {
    return false;
  }
  if (a.tools.length !== b.tools.length) return false;
  return a.tools.every((tool, idx) => tool === b.tools[idx]);
}

export interface SourceFilterSimplePanelProps {
  status: SourceFilterStatus;
  saving: boolean;
  errorCode: string | null;
  logSummary: { count: number; bytes: number; maxDays: number } | null;
  logUnavailable?: boolean;
  clearingLog?: boolean;
  defaultModelPickerOpen?: boolean;
  defaultRulesExpanded?: boolean;
  onSaveSimple: (next: SourceFilterSimpleConfig) => Promise<boolean>;
  onClearLog: () => Promise<boolean>;
}

export const SourceFilterSimplePanel: React.FC<SourceFilterSimplePanelProps> = ({
  status,
  saving,
  errorCode,
  logSummary,
  logUnavailable = false,
  clearingLog = false,
  defaultModelPickerOpen = false,
  defaultRulesExpanded = false,
  onSaveSimple,
  onClearLog,
}) => {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<SourceFilterSimpleConfig>(() => ({
    ...status.simple,
    tools: [...status.simple.tools],
  }));
  const [rulesOpen, setRulesOpen] = useState(defaultRulesExpanded);
  const [justSaved, setJustSaved] = useState(false);
  const [clearConfirmOpen, setClearConfirmOpen] = useState(false);
  const [clearError, setClearError] = useState(false);

  // Sync draft when server-stored simple config updates (e.g. after save or reload).
  const serverKey = useMemo(
    () => JSON.stringify(status.simple),
    [status.simple],
  );
  const [prevServerKey, setPrevServerKey] = useState(serverKey);
  if (prevServerKey !== serverKey) {
    setPrevServerKey(serverKey);
    setDraft({
      ...status.simple,
      tools: [...status.simple.tools],
    });
  }

  const visibleTools = status.x_search_supported ? ALL_TOOLS_WITH_X : BASE_TOOLS;
  const dirty = !sameSimpleConfig(draft, status.simple);
  const ready = isSimpleConfigReady(draft);
  const promptTooLong = draft.prompt.length > SOURCE_FILTER_PROMPT_MAX_LENGTH;
  const canSave = !saving && dirty && !promptTooLong;

  const toggleTool = (tool: SourceFilterSimpleTool) => {
    setJustSaved(false);
    setDraft((prev) => {
      const exists = prev.tools.includes(tool);
      const nextTools = exists
        ? prev.tools.filter((item) => item !== tool)
        : visibleTools.filter((item) => item === tool || prev.tools.includes(item));
      return { ...prev, tools: nextTools };
    });
  };

  const handleSave = async () => {
    if (!canSave) return;
    setJustSaved(false);
    const ok = await onSaveSimple({
      ...draft,
      tools: [...draft.tools],
    });
    if (ok) {
      setJustSaved(true);
    }
  };

  const handleConfirmClear = async () => {
    setClearError(false);
    const ok = await onClearLog();
    if (ok) {
      setClearConfirmOpen(false);
    } else {
      setClearError(true);
    }
  };

  const errorMessage = mapSourceFilterError(errorCode, t);
  const logCount = logSummary?.count ?? 0;
  const logBytes = logSummary?.bytes ?? 0;
  const canClearLog = !clearingLog && (logCount > 0 || logBytes > 0 || logUnavailable);
  const logSummaryLine = logUnavailable
    ? t('settings.experimental.sourceFilter.log.summaryUnavailable')
    : logSummary && logSummary.count > 0
      ? t('settings.experimental.sourceFilter.log.summaryRow', {
        count: logSummary.count,
        bytes: formatRewriteLogBytes(logSummary.bytes),
      })
      : t('settings.experimental.sourceFilter.log.summaryEmpty');

  const missingItems = useMemo(() => {
    const items: string[] = [];
    if (draft.tools.length === 0) {
      items.push(t('settings.experimental.sourceFilter.simple.incompleteMissingTools'));
    }
    if (!draft.model.trim()) {
      items.push(t('settings.experimental.sourceFilter.simple.incompleteMissingModel'));
    }
    if (!draft.prompt.trim()) {
      items.push(t('settings.experimental.sourceFilter.simple.incompleteMissingPrompt'));
    }
    return items;
  }, [draft.tools.length, draft.model, draft.prompt, t]);

  return (
    <div className="space-y-4">
      {/* 1. Tools checklist */}
      <SettingsPanel
        title={t('settings.experimental.sourceFilter.simple.toolsTitle')}
      >
        <div className="px-5 py-3">
          <div className="divide-y divide-border/70">
            {visibleTools.map((tool) => {
              const checked = draft.tools.includes(tool);
              return (
                <label
                  key={tool}
                  className="flex min-h-11 cursor-pointer items-start gap-3 py-2.5 first:pt-0.5 last:pb-0.5"
                >
                  <span className="pt-0.5">
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={saving}
                      onChange={() => toggleTool(tool)}
                      className="size-4 rounded border-border accent-mint"
                    />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                      <span className="text-[13.5px] font-medium text-foreground">
                        {t(`settings.experimental.sourceFilter.simple.toolNames.${tool}`)}
                      </span>
                      <code className="font-mono text-[11px] text-muted">{tool}</code>
                    </span>
                    <span className="mt-0.5 block text-[12px] leading-snug text-muted">
                      {t(`settings.experimental.sourceFilter.simple.toolDescs.${tool}`)}
                    </span>
                  </span>
                </label>
              );
            })}
          </div>

          {!status.x_search_supported && (
            <p className="mt-2.5 text-[12px] leading-relaxed text-muted">
              {t('settings.experimental.sourceFilter.simple.xSearchUnsupported')}
            </p>
          )}

          <p className="mt-2.5 border-t border-border/70 pt-2.5 text-[12px] leading-relaxed text-muted">
            {t('settings.experimental.sourceFilter.simple.toolsFootnote')}
          </p>
        </div>
      </SettingsPanel>

      {/* 2. Rewrite model + effort picker */}
      <SettingsPanel
        title={t('settings.experimental.sourceFilter.simple.modelTitle')}
        description={t('settings.experimental.sourceFilter.simple.modelHint')}
      >
        <div className="px-5 py-4">
          <SourceFilterModelPicker
            model={draft.model}
            effort={draft.effort}
            disabled={saving}
            defaultOpen={defaultModelPickerOpen}
            onChange={({ model, effort }) => {
              setJustSaved(false);
              setDraft((prev) => ({ ...prev, model, effort }));
            }}
          />
        </div>
      </SettingsPanel>

      {/* 3. Rewrite instruction + fixed rules disclosure */}
      <SettingsPanel
        title={t('settings.experimental.sourceFilter.simple.promptTitle')}
        actions={
          <span
            className={clsx(
              'font-mono text-[11.5px] tabular-nums',
              promptTooLong ? 'font-semibold text-destructive-ink' : 'text-muted',
            )}
          >
            {t('settings.experimental.sourceFilter.simple.promptCount', {
              current: draft.prompt.length,
              max: SOURCE_FILTER_PROMPT_MAX_LENGTH,
            })}
          </span>
        }
      >
        <div className="px-5 py-4">
          <textarea
            value={draft.prompt}
            disabled={saving}
            maxLength={SOURCE_FILTER_PROMPT_MAX_LENGTH}
            rows={5}
            aria-label={t('settings.experimental.sourceFilter.simple.promptTitle')}
            placeholder={t('settings.experimental.sourceFilter.simple.promptPlaceholder')}
            onChange={(event) => {
              setJustSaved(false);
              setDraft((prev) => ({ ...prev, prompt: event.target.value }));
            }}
            className="w-full resize-y rounded-xl border border-border bg-background px-3.5 py-2.5 text-[13.5px] leading-relaxed text-foreground placeholder:text-muted/80 focus:border-mint focus:outline-none disabled:opacity-60"
          />

          <div className="mt-3 rounded-xl border border-border/80 bg-wash/40">
            <button
              type="button"
              aria-expanded={rulesOpen}
              onClick={() => setRulesOpen((prev) => !prev)}
              className="flex min-h-11 w-full items-center justify-between gap-2 px-3 py-2 text-left text-[12.5px] font-medium text-foreground transition hover:bg-wash/60"
            >
              <span className="flex items-center gap-2">
                <Shield className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
                <span>{t('settings.experimental.sourceFilter.simple.fixedRulesTitle')}</span>
              </span>
              {rulesOpen
                ? <ChevronDown className="size-4 shrink-0 text-muted" aria-hidden="true" />
                : <ChevronRight className="size-4 shrink-0 text-muted" aria-hidden="true" />}
            </button>
            {rulesOpen && (
              <div className="border-t border-border/70 px-3 py-2.5 text-[12px] leading-relaxed text-muted">
                {t('settings.experimental.sourceFilter.simple.fixedRulesBody')}
              </div>
            )}
          </div>
        </div>
      </SettingsPanel>

      {/* 4. On failure policy */}
      <SettingsPanel
        title={t('settings.experimental.sourceFilter.simple.failureTitle')}
        description={t('settings.experimental.sourceFilter.simple.failureHint')}
      >
        <div className="px-5 py-4">
          <div
            className="space-y-2"
            role="radiogroup"
            aria-label={t('settings.experimental.sourceFilter.simple.failureTitle')}
          >
            {(['block', 'pass'] as readonly SourceFilterFailurePolicy[]).map((option) => {
              const selected = draft.on_failure === option;
              const titleKey = option === 'block'
                ? 'settings.experimental.sourceFilter.simple.failureBlockTitle'
                : 'settings.experimental.sourceFilter.simple.failurePassTitle';
              const descKey = option === 'block'
                ? 'settings.experimental.sourceFilter.simple.failureBlockDesc'
                : 'settings.experimental.sourceFilter.simple.failurePassDesc';
              return (
                <label
                  key={option}
                  className={clsx(
                    'flex min-h-11 cursor-pointer items-start gap-3 rounded-xl border px-3.5 py-2.5 transition',
                    selected
                      ? 'border-mint-border bg-mint-soft/50'
                      : 'border-border bg-background hover:bg-wash/40',
                  )}
                >
                  <span className="pt-0.5">
                    <input
                      type="radio"
                      name="source-filter-on-failure"
                      value={option}
                      checked={selected}
                      disabled={saving}
                      onChange={() => {
                        setJustSaved(false);
                        setDraft((prev) => ({ ...prev, on_failure: option }));
                      }}
                      className="size-4 accent-mint"
                    />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block text-[13.5px] font-medium text-foreground">{t(titleKey)}</span>
                    <span className="mt-0.5 block text-[12px] leading-snug text-muted">{t(descKey)}</span>
                  </span>
                </label>
              );
            })}
          </div>
        </div>
      </SettingsPanel>

      {/* 5. Rewrite log summary row */}
      <SettingsPanel
        title={t('settings.experimental.sourceFilter.log.title')}
        description={t('settings.experimental.sourceFilter.log.storageHint')}
      >
        <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-4">
          <div className="flex min-w-0 items-center gap-2 text-[13px] text-foreground">
            <FileText className="size-4 shrink-0 text-muted" aria-hidden="true" />
            <span className="truncate">{logSummaryLine}</span>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <Link
              to="/settings/experimental/source-filter/log"
              className="inline-flex min-h-10 items-center justify-center rounded-xl border border-border bg-background px-3.5 text-[12.5px] font-medium text-foreground transition hover:bg-wash"
            >
              {t('settings.experimental.sourceFilter.log.viewDiff')}
            </Link>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!canClearLog}
              onClick={() => {
                setClearError(false);
                setClearConfirmOpen(true);
              }}
              className="min-h-10 gap-1.5 rounded-xl px-3"
            >
              <Trash2 className="size-3.5" aria-hidden="true" />
              <span>{t('settings.experimental.sourceFilter.log.clear')}</span>
            </Button>
          </div>
        </div>
      </SettingsPanel>

      {/* 6. Error banner + sticky save bar */}
      {errorMessage && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-[12.5px] leading-relaxed text-destructive-ink"
        >
          <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <span>{errorMessage}</span>
        </div>
      )}

      <div className="sticky bottom-0 z-10 flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-border bg-surface/95 px-4 py-3 shadow-sm backdrop-blur">
        <div className="min-w-0 flex-1 text-[12.5px]">
          {!ready ? (
            <span className="text-muted">
              {t('settings.experimental.sourceFilter.simple.incompleteHint', {
                items: missingItems.join(t('settings.experimental.sourceFilter.simple.incompleteSeparator')),
              })}
            </span>
          ) : dirty ? (
            <span className="font-medium text-gold-ink">
              {t('settings.experimental.sourceFilter.simple.unsaved')}
            </span>
          ) : justSaved ? (
            <span className="inline-flex items-center gap-1 font-medium text-mint-ink">
              <Check className="size-3.5" aria-hidden="true" />
              <span>{t('settings.experimental.sourceFilter.simple.saved')}</span>
            </span>
          ) : (
            <span className="text-muted">
              {t('settings.experimental.sourceFilter.simple.saved')}
            </span>
          )}
        </div>
        <Button
          type="button"
          disabled={!canSave}
          onClick={() => void handleSave()}
          className="min-h-11 min-w-[96px] rounded-xl px-5"
        >
          {saving ? (
            <span className="inline-flex items-center gap-1.5">
              <Loader2 className="size-4 animate-spin" aria-hidden="true" />
              <span>{t('settings.experimental.sourceFilter.simple.saving')}</span>
            </span>
          ) : (
            t('settings.experimental.sourceFilter.simple.save')
          )}
        </Button>
      </div>

      {/* 7. Real timing footnote + honest non-lock limit */}
      <div className="space-y-2 rounded-xl border border-border/70 bg-wash/35 px-3.5 py-3 text-[12px] leading-relaxed text-muted">
        <p className="flex items-start gap-2">
          <Clock className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.simple.timingNote')}</span>
        </p>
        <p className="flex items-start gap-2">
          <Info className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.simple.honestLimit')}</span>
        </p>
      </div>

      <Dialog
        open={clearConfirmOpen}
        onOpenChange={(open) => {
          setClearConfirmOpen(open);
          if (!open) setClearError(false);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('settings.experimental.sourceFilter.log.clearConfirmTitle')}</DialogTitle>
            <DialogDescription>
              {logCount > 0
                ? t('settings.experimental.sourceFilter.log.clearConfirmBody', { count: logCount })
                : t('settings.experimental.sourceFilter.log.clearConfirmBodyRetained')}
            </DialogDescription>
          </DialogHeader>
          {clearError && (
            <p role="alert" className="text-[12.5px] text-destructive-ink">
              {t('settings.experimental.sourceFilter.log.clearFailed')}
            </p>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={clearingLog}
              onClick={() => {
                setClearError(false);
                setClearConfirmOpen(false);
              }}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={clearingLog}
              onClick={() => void handleConfirmClear()}
            >
              {clearingLog
                ? t('settings.experimental.sourceFilter.log.clearing')
                : t('settings.experimental.sourceFilter.log.clearConfirmAction')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
};
