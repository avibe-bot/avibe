// Simple-mode configuration panel for Settings › Experimental › Information cocoon.
// Covers tools (including conditional x_search), Vibey model + effort picker,
// rewrite prompt (<=2000 chars + fixed rules disclosure), failure policy,
// quiet rewrite log link row, sticky save bar with field-specific 400 error mapping,
// and timing footnote.
import React, { useState } from 'react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Loader2,
  Shield,
} from 'lucide-react';

import { Button } from '@/components/ui/button';
import { SettingsPanel } from '../SettingsPrimitives';
import {
  formatRewriteLogBytes,
  SOURCE_FILTER_PROMPT_MAX_LENGTH,
  type SourceFilterFailurePolicy,
  type SourceFilterStatus,
} from './sourceFilterApi';
import { SourceFilterModelPicker } from './SourceFilterModelPicker';
import { mapSourceFilterError } from './sourceFilterFormat';
import {
  AutoGrowInstructionField,
  LabelWithHint,
  SourceFilterFailureSegment,
  SourceFilterGlassCard,
  SourceFilterInstructionNotes,
  SourceFilterRow,
  SourceFilterRowLabel,
  SourceFilterToolGrid,
  VDivider,
} from './SourceFilterDesktopPrimitives';
import type { SimpleDraftState } from './useSourceFilterSimpleDraft';


export interface SourceFilterSimpleDesktopSheetProps {
  status: SourceFilterStatus;
  draftState: SimpleDraftState;
  saving: boolean;
  errorCode: string | null;
  defaultModelPickerOpen?: boolean;
}

/** Variant A desktop simple-mode sheet: 128px label-column rows inside one frosted card. */
export const SourceFilterSimpleDesktopSheet: React.FC<SourceFilterSimpleDesktopSheetProps> = ({
  status,
  draftState,
  saving,
  errorCode,
  defaultModelPickerOpen = false,
}) => {
  const { t } = useTranslation();
  const {
    draft,
    visibleTools,
    ready,
    promptTooLong,
    missingItems,
    toggleTool,
    setModelAndEffort,
    setPrompt,
    setOnFailure,
  } = draftState;
  const errorMessage = mapSourceFilterError(errorCode, t);
  const failureDescKey = draft.on_failure === 'block'
    ? 'settings.experimental.sourceFilter.simple.failureBlockDesc'
    : 'settings.experimental.sourceFilter.simple.failurePassDesc';

  return (
    <>
      {errorMessage && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-[12.5px] leading-relaxed text-destructive-ink"
        >
          <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <span>{errorMessage}</span>
        </div>
      )}

      {!ready && (
        <p className="rounded-xl border border-border/80 bg-surface/75 px-4 py-2.5 text-[12.5px] text-muted">
          {t('settings.experimental.sourceFilter.simple.incompleteHint', {
            items: missingItems.join(t('settings.experimental.sourceFilter.simple.incompleteSeparator')),
          })}
        </p>
      )}

      <SourceFilterGlassCard>
        <SourceFilterRow first label={<SourceFilterRowLabel>{t('settings.experimental.sourceFilter.simple.toolsTitle')}</SourceFilterRowLabel>}>
          <SourceFilterToolGrid
            tools={visibleTools}
            selected={draft.tools}
            xSearchSupported={status.x_search_supported}
            disabled={saving}
            onToggle={toggleTool}
          />
        </SourceFilterRow>

        <SourceFilterRow
          label={<LabelWithHint label={t('settings.experimental.sourceFilter.simple.modelTitle')} hint={t('settings.experimental.sourceFilter.simple.modelHint')} />}
        >
          <div className="flex flex-wrap items-start gap-4">
            <SourceFilterModelPicker
              variant="route-trigger"
              model={draft.model}
              effort={draft.effort}
              disabled={saving}
              defaultOpen={defaultModelPickerOpen}
              onChange={setModelAndEffort}
            />
            <span className="mt-1.5 hidden sm:inline-flex"><VDivider /></span>
            <div className="flex min-w-0 flex-col gap-1.5">
              <div className="flex flex-wrap items-center gap-3">
                <LabelWithHint
                  className="whitespace-nowrap"
                  label={t('settings.experimental.sourceFilter.simple.failureTitle')}
                  hint={t('settings.experimental.sourceFilter.simple.failureHint')}
                />
                <SourceFilterFailureSegment
                  value={draft.on_failure}
                  disabled={saving}
                  onChange={setOnFailure}
                />
              </div>
              <span className="text-[12px] leading-snug text-muted">{t(failureDescKey)}</span>
            </div>
          </div>
        </SourceFilterRow>

        <SourceFilterRow
          label={(
            <div className="flex flex-col gap-1">
              <SourceFilterRowLabel>{t('settings.experimental.sourceFilter.simple.promptTitle')}</SourceFilterRowLabel>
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
            </div>
          )}
        >
          <div className="flex flex-col gap-3">
            <AutoGrowInstructionField
              value={draft.prompt}
              disabled={saving}
              onChange={setPrompt}
            />
            <SourceFilterInstructionNotes />
          </div>
        </SourceFilterRow>
      </SourceFilterGlassCard>
    </>
  );
};

export interface SourceFilterSimplePanelProps {
  status: SourceFilterStatus;
  draftState: SimpleDraftState;
  saving: boolean;
  errorCode: string | null;
  logSummary: { count: number; bytes: number; maxDays: number } | null;
  logUnavailable?: boolean;
  defaultModelPickerOpen?: boolean;
  defaultRulesExpanded?: boolean;
}

export const SourceFilterSimplePanel: React.FC<SourceFilterSimplePanelProps> = ({
  status,
  draftState,
  saving,
  errorCode,
  logSummary,
  logUnavailable = false,
  defaultModelPickerOpen = false,
  defaultRulesExpanded = false,
}) => {
  const { t } = useTranslation();
  const [rulesOpen, setRulesOpen] = useState(defaultRulesExpanded);
  const {
    draft,
    visibleTools,
    dirty,
    ready,
    promptTooLong,
    canSave,
    justSaved,
    missingItems,
    toggleTool,
    setModelAndEffort,
    setPrompt,
    setOnFailure,
    handleSave,
  } = draftState;

  const errorMessage = mapSourceFilterError(errorCode, t);
  const logSummaryLine = logUnavailable
    ? t('settings.experimental.sourceFilter.log.summaryUnavailable')
    : logSummary && logSummary.count > 0
      ? t('settings.experimental.sourceFilter.log.summaryRow', {
        count: logSummary.count,
        bytes: formatRewriteLogBytes(logSummary.bytes),
      })
      : t('settings.experimental.sourceFilter.log.summaryEmpty');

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
            onChange={setModelAndEffort}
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
            onChange={(event) => setPrompt(event.target.value)}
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
                      onChange={() => setOnFailure(option)}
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

      {/* 5. Quiet rewrite log link row */}
      <SettingsPanel
        variant="preference"
        title={t('settings.experimental.sourceFilter.log.title')}
        description={logSummaryLine}
        actions={(
          <Link
            to="/settings/experimental/source-filter/log"
            className="inline-flex min-h-10 items-center justify-center rounded-xl border border-border bg-background px-3.5 text-[12.5px] font-medium text-foreground transition hover:bg-wash"
          >
            {t('settings.experimental.sourceFilter.log.view')}
          </Link>
        )}
      />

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

      {/* 7. Real timing footnote */}
      <p className="flex items-start gap-2 rounded-xl border border-border/70 bg-wash/35 px-3.5 py-3 text-[12px] leading-relaxed text-muted">
        <Clock className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
        <span>{t('settings.experimental.sourceFilter.simple.timingNote')}</span>
      </p>
    </div>
  );
};
