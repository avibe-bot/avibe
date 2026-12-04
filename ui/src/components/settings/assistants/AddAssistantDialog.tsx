import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { Check, Info, Loader2, Search, Send, Terminal, Trash2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { SegmentedRadio } from '@/components/ui/segmented';
import { useApi } from '@/context/ApiContext';
import { useToast } from '@/context/ToastContext';
import {
  assistantErrorKeyFrom,
  formatTrialDuration,
  isPersistedAssistantError,
  isTrialMessageOnlyError,
  persistedAssistantIdFrom,
  type CustomAssistant,
  type TrialErrorKey,
} from '@/lib/customAssistants';
import { isComposingKey } from '@/lib/imeComposition';

import { ACP_ASSISTANT_PRESETS } from './acpPresets';
import { CapabilityResultCard, type CapabilitySnapshot } from './CapabilityResultCard';
import './add-assistant.css';

type InputMode = 'preset' | 'custom';
type DialogStage = 'pick' | 'trying' | 'result' | 'trial-reply' | 'error';

const EMPTY_SNAPSHOT: CapabilitySnapshot = {
  canConverse: null,
  canResume: null,
  offersModels: null,
  signIn: null,
};

function firstCommandToken(command: string): string {
  const trimmed = command.trim();
  if (!trimmed) return '';
  const match = trimmed.match(/^"([^"]+)"|^'([^']+)'|^(\S+)/);
  return match?.[1] || match?.[2] || match?.[3] || trimmed;
}

export interface AddAssistantDialogProps {
  open: boolean;
  onClose: () => void;
  /** Existing assistant when opened via Configure; omitted when adding a new one. */
  assistant?: CustomAssistant | null;
  onSaved: (assistant: CustomAssistant) => void;
  onRemoved?: (id: string) => void;
  /** Refresh persisted listing via GET when a write commits but runtime reconciliation fails. */
  onRefresh?: () => Promise<void> | void;
}

const PermissionNote: React.FC = () => {
  const { t } = useTranslation();
  return (
    <div className="flex items-start gap-2 rounded-lg bg-field/70 px-3 py-2 text-[12px] leading-relaxed text-muted">
      <Info className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
      <span>{t('settings.backends.addAssistant.permissionNote')}</span>
    </div>
  );
};

export const AddAssistantDialog: React.FC<AddAssistantDialogProps> = (props) => {
  if (!props.open) return null;
  return <AddAssistantDialogBody key={props.assistant?.id ?? 'new'} {...props} />;
};

const AddAssistantDialogBody: React.FC<AddAssistantDialogProps> = ({
  open,
  onClose,
  assistant = null,
  onSaved,
  onRemoved,
  onRefresh,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();

  const isEdit = Boolean(assistant);
  const [mode, setMode] = useState<InputMode>(isEdit ? 'custom' : 'preset');
  const [stage, setStage] = useState<DialogStage>('pick');
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedPresetId, setSelectedPresetId] = useState<string | null>(null);
  const [customName, setCustomName] = useState(assistant?.name ?? '');
  const [customCommand, setCustomCommand] = useState(assistant?.command ?? '');

  const [snapshot, setSnapshot] = useState<CapabilitySnapshot>(EMPTY_SNAPSHOT);
  const [trialId, setTrialId] = useState<string | null>(null);
  const [errorKey, setErrorKey] = useState<TrialErrorKey | null>(null);
  const [missingCommand, setMissingCommand] = useState<string | null>(null);

  const [trialDraft, setTrialDraft] = useState(() =>
    t('settings.backends.addAssistant.trialDefaultPrompt') as string,
  );
  const [sendingTrial, setSendingTrial] = useState(false);
  const [trialMessageError, setTrialMessageError] = useState<TrialErrorKey | null>(null);
  const [trialExchange, setTrialExchange] = useState<{
    prompt: string;
    reply: string;
    durationMs: number;
  } | null>(null);

  const [saving, setSaving] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [removing, setRemoving] = useState(false);

  const abortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const dialogTitleRef = useRef<HTMLHeadingElement | null>(null);
  const presetButtonRefs = useRef<Array<HTMLButtonElement | null>>([]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const filteredPresets = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return ACP_ASSISTANT_PRESETS;
    return ACP_ASSISTANT_PRESETS.filter((item) =>
      `${item.name} ${item.command} ${item.publisher ?? ''} ${item.id}`.toLowerCase().includes(q),
    );
  }, [searchQuery]);

  const selectedPreset = useMemo(
    () => (selectedPresetId ? filteredPresets.find((item) => item.id === selectedPresetId) ?? null : null),
    [filteredPresets, selectedPresetId],
  );

  const usePresetSelection = !isEdit && mode === 'preset' && stage === 'pick';
  const activeName = usePresetSelection ? (selectedPreset?.name ?? '') : customName.trim();
  const activeCommand = usePresetSelection ? (selectedPreset?.command ?? '') : customCommand.trim();

  const commandChangedInEdit = Boolean(
    isEdit && assistant && customCommand.trim() !== assistant.command.trim(),
  );
  const canSaveDirectlyInEdit = Boolean(
    isEdit && assistant && stage === 'pick' && !commandChangedInEdit && activeName.length > 0,
  );
  const canSubmitProbe = activeName.length > 0 && activeCommand.length > 0;

  const cancelInFlight = () => {
    abortRef.current?.abort();
    abortRef.current = null;
  };

  const handleClose = () => {
    if (saving || removing) return;
    cancelInFlight();
    onClose();
  };

  const handleEditDetails = () => {
    cancelInFlight();
    if (!isEdit && mode === 'preset') {
      if (selectedPreset) {
        setCustomName(selectedPreset.name);
        setCustomCommand(selectedPreset.command);
      }
      setMode('custom');
    }
    setStage('pick');
    setErrorKey(null);
    setMissingCommand(null);
    setTrialMessageError(null);
  };

  const runProbe = async () => {
    if (!canSubmitProbe) return;
    cancelInFlight();
    const controller = new AbortController();
    abortRef.current = controller;

    const targetName = activeName;
    const targetCommand = activeCommand;

    // Copy the picked preset into custom fields once when leaving pick so
    // Edit, error-state edits, and retries all operate on the displayed fields.
    if (usePresetSelection) {
      setCustomName(targetName);
      setCustomCommand(targetCommand);
    }

    setStage('trying');
    setSnapshot(EMPTY_SNAPSHOT);
    setTrialId(null);
    setErrorKey(null);
    setMissingCommand(null);
    setTrialMessageError(null);
    setTrialExchange(null);

    try {
      const result = await api.trialCustomAssistant(
        {
          command: targetCommand,
          message: t('settings.backends.addAssistant.probePrompt') as string,
        },
        {
          signal: controller.signal,
          onProgress: (event) => {
            if (!mountedRef.current || controller.signal.aborted) return;
            setSnapshot((prev) => ({
              ...prev,
              canResume: event.can_resume !== null ? event.can_resume : prev.canResume,
              offersModels: event.offers_models !== null ? event.offers_models : prev.offersModels,
            }));
          },
        },
      );

      if (!mountedRef.current || controller.signal.aborted) return;

      setSnapshot({
        canConverse: result.can_converse,
        canResume: result.can_resume,
        offersModels: result.offers_models,
        signIn: result.sign_in,
      });

      if (result.error === 'command_not_found') {
        setMode('custom');
        setErrorKey('command_not_found');
        setMissingCommand(result.command_name || firstCommandToken(targetCommand));
        setStage('error');
        return;
      }

      if (result.error === 'needs_sign_in' || result.sign_in === 'needs_sign_in') {
        setSnapshot({
          canConverse: false,
          canResume: result.can_resume,
          offersModels: result.offers_models,
          signIn: 'needs_sign_in',
        });
        setStage('result');
        return;
      }

      if (result.error || !result.can_converse) {
        setMode('custom');
        const probeError =
          !result.error || isTrialMessageOnlyError(result.error)
            ? 'connection_failed'
            : result.error;
        setErrorKey(probeError);
        setStage('error');
        return;
      }

      setTrialId(result.trial_id);
      setStage('result');
    } catch (err) {
      if (controller.signal.aborted || !mountedRef.current) return;
      const key = assistantErrorKeyFrom(err);
      setMode('custom');
      setErrorKey(key ?? 'connection_failed');
      setStage('error');
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
    }
  };

  const runTrialMessage = async () => {
    const prompt = trialDraft.trim();
    if (!prompt || sendingTrial || !activeCommand) return;
    cancelInFlight();
    const controller = new AbortController();
    abortRef.current = controller;

    setSendingTrial(true);
    setTrialMessageError(null);
    try {
      const result = await api.trialCustomAssistant(
        { command: activeCommand, message: prompt },
        { signal: controller.signal },
      );
      if (!mountedRef.current || controller.signal.aborted) return;

      if (result.trial_id) {
        setTrialId(result.trial_id);
      }

      if (result.error === 'needs_sign_in' || result.sign_in === 'needs_sign_in') {
        setSnapshot((prev) => ({ ...prev, canConverse: false, signIn: 'needs_sign_in' }));
        setTrialId(null);
        setStage('result');
        return;
      }

      if (result.error) {
        setTrialMessageError(result.error);
        return;
      }

      if (result.reply !== null) {
        setTrialExchange({
          prompt,
          reply: result.reply,
          durationMs: result.duration_ms,
        });
        setStage('trial-reply');
      } else {
        setTrialMessageError('empty_response');
      }
    } catch (err) {
      if (controller.signal.aborted || !mountedRef.current) return;
      const key = assistantErrorKeyFrom(err);
      setTrialMessageError(key ?? 'connection_failed');
    } finally {
      if (mountedRef.current) setSendingTrial(false);
      if (abortRef.current === controller) abortRef.current = null;
    }
  };

  const handleSave = async () => {
    if (saving || !activeName) return;
    if (!canSaveDirectlyInEdit && !trialId) return;

    setSaving(true);
    try {
      if (isEdit && assistant) {
        const patch: { name?: string; command?: string; trial_id?: string } = {
          name: activeName,
        };
        if (commandChangedInEdit && trialId) {
          patch.command = activeCommand;
          patch.trial_id = trialId;
        }
        const res = await api.updateCustomAssistant(assistant.id, patch);
        onSaved(res.assistant);
        if (!mountedRef.current) return;
        showToast(t('common.saved') as string, 'success');
        onClose();
      } else if (trialId) {
        const res = await api.createCustomAssistant({
          name: activeName,
          command: activeCommand,
          trial_id: trialId,
          enabled: true,
        });
        onSaved(res.assistant);
        if (!mountedRef.current) return;
        showToast(t('common.saved') as string, 'success');
        onClose();
      }
    } catch (err) {
      if (isPersistedAssistantError(err)) {
        void onRefresh?.();
        if (!mountedRef.current) return;
        setTrialId(null);
        showToast(
          t('settings.backends.addAssistant.errors.persisted_reconcile_failed') as string,
          'error',
        );
        onClose();
        return;
      }
      if (!mountedRef.current) return;
      const key = assistantErrorKeyFrom(err);
      if (key === 'trial_expired' || key === 'invalid_command') {
        setTrialId(null);
        setMode('custom');
        setErrorKey(key);
        setStage('error');
        return;
      }
      if (key === 'trial_busy') {
        showToast(t('settings.backends.addAssistant.errors.trial_busy') as string, 'error');
        return;
      }
      showToast(t('common.saveFailed') as string, 'error');
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  };

  const handleRemove = async () => {
    if (!assistant || removing) return;
    setRemoving(true);
    try {
      await api.removeCustomAssistant(assistant.id);
      onRemoved?.(assistant.id);
      if (!mountedRef.current) return;
      onClose();
    } catch (err) {
      if (isPersistedAssistantError(err)) {
        if (onRefresh) {
          void onRefresh();
        } else {
          onRemoved?.(persistedAssistantIdFrom(err) ?? assistant.id);
        }
        if (!mountedRef.current) return;
        showToast(
          t('settings.backends.addAssistant.errors.persisted_reconcile_failed') as string,
          'error',
        );
        onClose();
        return;
      }
      if (!mountedRef.current) return;
      showToast(t('common.saveFailed') as string, 'error');
    } finally {
      if (mountedRef.current) setRemoving(false);
    }
  };

  const needsSignIn = stage === 'result' && snapshot.signIn === 'needs_sign_in';
  const canSaveAfterTrial =
    (stage === 'result' || stage === 'trial-reply') &&
    !needsSignIn &&
    Boolean(trialId);

  const errorSentence = (key: TrialErrorKey): string => {
    switch (key) {
      case 'unsupported_protocol':
        return t('settings.backends.addAssistant.errors.unsupported_protocol');
      case 'session_failed':
        return t('settings.backends.addAssistant.errors.session_failed');
      case 'timed_out':
        return t('settings.backends.addAssistant.errors.timed_out');
      case 'incomplete_response':
        return t('settings.backends.addAssistant.errors.incomplete_response');
      case 'empty_response':
        return t('settings.backends.addAssistant.errors.empty_response');
      case 'reply_too_large':
        return t('settings.backends.addAssistant.errors.reply_too_large');
      case 'needs_sign_in':
        return t('settings.backends.addAssistant.errors.needs_sign_in');
      case 'invalid_command':
        return t('settings.backends.addAssistant.errors.invalid_command');
      case 'trial_busy':
        return t('settings.backends.addAssistant.errors.trial_busy');
      case 'trial_expired':
        return t('settings.backends.addAssistant.errors.trial_expired');
      case 'connection_failed':
      default:
        return t('settings.backends.addAssistant.errors.connection_failed');
    }
  };

  const verifiedTickLabels = useMemo(() => {
    const items: string[] = [];
    if (snapshot.canConverse) items.push(t('settings.backends.addAssistant.capCanChat'));
    if (snapshot.canResume) items.push(t('settings.backends.addAssistant.capCanResume'));
    if (snapshot.offersModels) items.push(t('settings.backends.addAssistant.capCanChooseModel'));
    if (snapshot.signIn === 'usable') items.push(t('settings.backends.addAssistant.capSignedIn'));
    return items;
  }, [snapshot, t]);

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) handleClose();
      }}
    >
      <DialogContent
        keepOnOutsideClick
        closeLabel={t('common.close') as string}
        mobileSheetHeight="tall"
        {...(isEdit ? { 'aria-describedby': undefined } : {})}
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          dialogTitleRef.current?.focus();
        }}
        onEscapeKeyDown={(event) => {
          if (saving || removing) event.preventDefault();
        }}
        className="flex flex-col gap-0 overflow-hidden p-0 md:h-[620px] md:max-w-[540px] max-md:h-[85dvh] max-md:pt-2.5"
      >
        {/* Fixed header */}
        <div className="flex shrink-0 flex-col gap-1.5 border-b border-border px-6 pb-4 pt-5 max-md:px-5 max-md:pb-3.5 max-md:pt-3">
          <div className="flex items-center gap-3 pr-7">
            <div className="flex size-9 shrink-0 items-center justify-center rounded-[10px] bg-mint-soft text-mint-ink">
              <Terminal className="size-[18px]" />
            </div>
            <DialogTitle
              ref={dialogTitleRef}
              tabIndex={-1}
              className="text-[16px] font-semibold tracking-tight text-foreground outline-none"
            >
              {isEdit && assistant
                ? t('settings.backends.addAssistant.configureTitle', { name: assistant.name })
                : t('settings.backends.addAssistant.dialogTitle')}
            </DialogTitle>
          </div>
          {!isEdit && (
            <DialogDescription className="text-[12px] leading-relaxed text-muted">
              {t('settings.backends.addAssistant.dialogDescription')}
            </DialogDescription>
          )}
        </div>

        {/* Stable scrolling middle */}
        <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-6 py-4 max-md:px-5">
          {/* Stage: Pick (preset list or custom command) */}
          {stage === 'pick' && (
            <div key={`pick-${mode}`} className="add-assistant-stage">
              {!isEdit && (
                <SegmentedRadio
                  value={mode}
                  onChange={(next) => {
                    setMode(next);
                    setErrorKey(null);
                  }}
                  ariaLabel={t('settings.backends.addAssistant.modeAriaLabel') as string}
                  className="grid w-full shrink-0 grid-cols-2"
                  options={[
                    { id: 'preset', label: t('settings.backends.addAssistant.tabList') },
                    { id: 'custom', label: t('settings.backends.addAssistant.tabCustom') },
                  ]}
                />
              )}

              {!isEdit && mode === 'preset' ? (
                <>
                  <div className="relative shrink-0">
                    <Search
                      size={14}
                      className="pointer-events-none absolute left-3 top-1/2 z-10 -translate-y-1/2 text-muted"
                    />
                    <Input
                      type="search"
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                      placeholder={
                        t('settings.backends.addAssistant.searchPlaceholder', {
                          count: ACP_ASSISTANT_PRESETS.length,
                        }) as string
                      }
                      aria-label={
                        t('settings.backends.addAssistant.searchPlaceholder', {
                          count: ACP_ASSISTANT_PRESETS.length,
                        }) as string
                      }
                      className="h-9 pl-9 pr-3 text-[13px]"
                    />
                  </div>

                  {filteredPresets.length === 0 ? (
                    <div className="flex flex-col items-center justify-center gap-2 rounded-xl border border-edge bg-surface px-4 py-8 text-center">
                      <p className="text-[12.5px] leading-relaxed text-muted">
                        {t('settings.backends.addAssistant.noMatch')}
                      </p>
                    </div>
                  ) : (
                    <div
                      role="radiogroup"
                      aria-label={t('settings.backends.addAssistant.tabList') as string}
                      className="min-h-0 flex-1 divide-y divide-border overflow-y-auto rounded-xl border border-edge bg-surface shadow-elevation-0"
                    >
                      {filteredPresets.map((preset, index) => {
                        const selected = preset.id === selectedPreset?.id;
                        const isTabStop = selected || (!selectedPreset && index === 0);
                        return (
                          <button
                            key={preset.id}
                            ref={(el) => {
                              presetButtonRefs.current[index] = el;
                            }}
                            type="button"
                            role="radio"
                            aria-checked={selected}
                            data-preset-id={preset.id}
                            tabIndex={isTabStop ? 0 : -1}
                            onClick={() => setSelectedPresetId(preset.id)}
                            onKeyDown={(e) => {
                              if (isComposingKey(e)) return;
                              let nextIndex = -1;
                              if (e.key === 'ArrowDown') {
                                nextIndex = (index + 1) % filteredPresets.length;
                              } else if (e.key === 'ArrowUp') {
                                nextIndex =
                                  (index - 1 + filteredPresets.length) % filteredPresets.length;
                              } else if (e.key === 'Home') {
                                nextIndex = 0;
                              } else if (e.key === 'End') {
                                nextIndex = filteredPresets.length - 1;
                              }
                              if (nextIndex >= 0) {
                                e.preventDefault();
                                const nextPreset = filteredPresets[nextIndex];
                                setSelectedPresetId(nextPreset.id);
                                presetButtonRefs.current[nextIndex]?.focus();
                              }
                            }}
                            className={clsx(
                              'flex w-full items-center gap-3 px-3.5 py-2.5 text-left transition-colors',
                              selected ? 'bg-mint-soft/45' : 'hover:bg-wash',
                            )}
                          >
                            <span
                              className={clsx(
                                'flex size-7 shrink-0 items-center justify-center rounded-md text-[11px] font-semibold',
                                selected ? 'bg-mint-soft text-mint-ink' : 'bg-field text-muted',
                              )}
                            >
                              {preset.name.slice(0, 2).toUpperCase()}
                            </span>
                            <span className="min-w-0 flex-1">
                              <span className="flex items-center gap-1.5">
                                <span className="truncate text-[13px] font-semibold text-foreground">
                                  {preset.name}
                                </span>
                                {preset.publisher && (
                                  <span className="text-[11px] text-muted">{preset.publisher}</span>
                                )}
                              </span>
                              <span className="block truncate font-mono text-[11px] text-muted">
                                {preset.command}
                              </span>
                            </span>
                            {selected && (
                              <span className="flex size-5 shrink-0 items-center justify-center rounded-full bg-mint-soft text-mint-ink">
                                <Check className="size-3.5 stroke-[2.5]" />
                              </span>
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )}

                  <div className="shrink-0">
                    <PermissionNote />
                  </div>
                </>
              ) : (
                <>
                  <div className="flex flex-col gap-4 pt-1">
                    <div className="flex flex-col gap-1.5">
                      <label
                        htmlFor="add-acp-name"
                        className="text-[12px] font-medium text-foreground"
                      >
                        {t('settings.backends.addAssistant.nameLabel')}
                      </label>
                      <Input
                        id="add-acp-name"
                        value={customName}
                        onChange={(e) => setCustomName(e.target.value)}
                        placeholder={t('settings.backends.addAssistant.namePlaceholder') as string}
                        className="text-[13px]"
                      />
                    </div>

                    <div className="flex flex-col gap-1.5">
                      <label
                        htmlFor="add-acp-command"
                        className="text-[12px] font-medium text-foreground"
                      >
                        {t('settings.backends.addAssistant.commandLabel')}
                      </label>
                      <Input
                        id="add-acp-command"
                        value={customCommand}
                        onChange={(e) => setCustomCommand(e.target.value)}
                        placeholder={t('settings.backends.addAssistant.commandPlaceholder') as string}
                        className="font-mono text-[13px]"
                      />
                      <p className="text-[11px] leading-relaxed text-muted">
                        {t('settings.backends.addAssistant.commandHelper')}
                      </p>
                    </div>
                  </div>

                  {/* Inline remove inside Configure (no second dialog) */}
                  {isEdit && assistant && (
                    <div className="mt-1 flex flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3">
                      <div className="flex items-center justify-between gap-3">
                        <span className="text-[12.5px] font-medium text-foreground">
                          {t('settings.backends.addAssistant.removeButton')}
                        </span>
                        {!confirmRemove && (
                          <Button
                            type="button"
                            variant="destructive-soft"
                            size="xs"
                            onClick={() => setConfirmRemove(true)}
                            disabled={saving || removing}
                          >
                            <Trash2 className="size-3.5" />
                            {t('settings.backends.addAssistant.removeButton')}
                          </Button>
                        )}
                      </div>
                      <div
                        className="add-assistant-disclose"
                        data-open={confirmRemove ? 'true' : 'false'}
                        aria-hidden={!confirmRemove || undefined}
                        inert={!confirmRemove || undefined}
                      >
                        <div className="add-assistant-disclose-inner">
                          {confirmRemove && (
                            <div className="flex flex-col gap-2.5 pt-1">
                              <p className="text-[12px] leading-relaxed text-muted">
                                {t('settings.backends.addAssistant.removeConfirm')}
                              </p>
                              <div className="flex items-center justify-end gap-2">
                                <Button
                                  type="button"
                                  variant="secondary"
                                  size="xs"
                                  onClick={() => setConfirmRemove(false)}
                                  disabled={removing}
                                >
                                  {t('common.cancel')}
                                </Button>
                                <Button
                                  type="button"
                                  variant="destructive"
                                  size="xs"
                                  onClick={() => void handleRemove()}
                                  disabled={removing}
                                >
                                  {removing ? (
                                    <Loader2 className="size-3.5 motion-safe:animate-spin" />
                                  ) : (
                                    <Trash2 className="size-3.5" />
                                  )}
                                  {t('settings.backends.addAssistant.removeButton')}
                                </Button>
                              </div>
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  )}

                  {!isEdit && (
                    <div className="mt-auto shrink-0 pt-2">
                      <PermissionNote />
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          {/* Stage: Error (command not found or connection error) — editable in place */}
          {stage === 'error' && (
            <div key="error" className="add-assistant-stage">
              <div className="flex flex-col gap-3">
                <div className="flex flex-col gap-1.5">
                  <label
                    htmlFor="add-acp-name-error"
                    className="text-[12px] font-medium text-foreground"
                  >
                    {t('settings.backends.addAssistant.nameLabel')}
                  </label>
                  <Input
                    id="add-acp-name-error"
                    value={customName}
                    onChange={(e) => setCustomName(e.target.value)}
                    className="text-[13px]"
                  />
                </div>

                <div className="flex flex-col gap-1.5">
                  <label
                    htmlFor="add-acp-command-error"
                    className="text-[12px] font-medium text-foreground"
                  >
                    {t('settings.backends.addAssistant.commandLabel')}
                  </label>
                  <Input
                    id="add-acp-command-error"
                    value={customCommand}
                    onChange={(e) => setCustomCommand(e.target.value)}
                    className="border-gold/50 font-mono text-[13px]"
                  />
                </div>
              </div>

              <div
                role="status"
                className="flex flex-col gap-2 rounded-xl border border-gold/35 bg-gold/[0.06] px-4 py-3.5"
              >
                {errorKey === 'command_not_found' ? (
                  <>
                    <div className="flex items-center gap-2 text-[13px] font-semibold text-foreground">
                      <Info className="size-4 shrink-0 text-gold-ink" aria-hidden="true" />
                      <span>
                        {t('settings.backends.addAssistant.notFoundTitle', {
                          command: missingCommand || firstCommandToken(activeCommand),
                        })}
                      </span>
                    </div>
                    <p className="text-[12px] leading-relaxed text-muted">
                      {t('settings.backends.addAssistant.notFoundBody', {
                        name: activeName,
                        command: missingCommand || firstCommandToken(activeCommand),
                      })}
                    </p>
                  </>
                ) : (
                  <div className="flex items-start gap-2.5 text-[12.5px] leading-relaxed text-foreground">
                    <Info className="mt-0.5 size-4 shrink-0 text-gold-ink" aria-hidden="true" />
                    <span>{errorSentence(errorKey ?? 'connection_failed')}</span>
                  </div>
                )}
              </div>

              {!isEdit && (
                <div className="mt-auto shrink-0 pt-2">
                  <PermissionNote />
                </div>
              )}
            </div>
          )}

          {/* Stage: Trying */}
          {stage === 'trying' && (
            <div key="trying" className="add-assistant-stage">
              <div className="flex shrink-0 items-center justify-between gap-3 rounded-xl border border-edge bg-surface-2/60 px-3.5 py-2.5">
                <div className="flex min-w-0 items-center gap-2.5">
                  <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-cyan-soft text-cyan-ink">
                    <Terminal className="size-4" />
                  </span>
                  <div className="min-w-0">
                    <p className="truncate text-[13px] font-semibold text-foreground">{activeName}</p>
                    <p className="truncate font-mono text-[11px] text-muted">{activeCommand}</p>
                  </div>
                </div>
              </div>

              <div className="flex items-center gap-2.5 px-1 text-[13px] font-medium text-foreground">
                <Loader2 className="size-4 shrink-0 text-mint-ink motion-safe:animate-spin" />
                <span>{t('settings.backends.addAssistant.tryingTitle', { name: activeName })}</span>
              </div>

              <CapabilityResultCard snapshot={snapshot} checking />

              <p className="px-1 text-[12px] text-muted">
                {t('settings.backends.addAssistant.tryingSubtitle')}
              </p>
            </div>
          )}

          {/* Stage: Result card (all ticks, unknown sign-in, or needs sign-in) */}
          {stage === 'result' && (
            <div key={`result-${needsSignIn ? 'auth' : 'ok'}`} className="add-assistant-stage">
              <div className="flex shrink-0 items-center justify-between gap-3 rounded-xl border border-edge bg-surface-2/60 px-3.5 py-2.5">
                <div className="flex min-w-0 items-center gap-2.5">
                  <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-cyan-soft text-cyan-ink">
                    <Terminal className="size-4" />
                  </span>
                  <div className="min-w-0">
                    <p className="truncate text-[13px] font-semibold text-foreground">{activeName}</p>
                    <p className="truncate font-mono text-[11px] text-muted">{activeCommand}</p>
                  </div>
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  className="min-h-[36px] px-2.5"
                  onClick={handleEditDetails}
                  disabled={sendingTrial || saving}
                >
                  {t('settings.backends.addAssistant.editAction')}
                </Button>
              </div>

              <CapabilityResultCard snapshot={snapshot} checking={false} />

              {!needsSignIn && (
                <div className="flex shrink-0 flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
                  <label
                    htmlFor="add-acp-trial-input"
                    className="text-[12px] font-medium text-foreground"
                  >
                    {t('settings.backends.addAssistant.trialPromptLabel')}
                  </label>
                  <div className="flex items-center gap-2">
                    <Input
                      id="add-acp-trial-input"
                      value={trialDraft}
                      onChange={(e) => setTrialDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && !e.shiftKey && !isComposingKey(e)) {
                          e.preventDefault();
                          void runTrialMessage();
                        }
                      }}
                      disabled={sendingTrial || saving}
                      className="h-9 flex-1 text-[13px]"
                    />
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      onClick={() => void runTrialMessage()}
                      disabled={sendingTrial || saving || trialDraft.trim().length === 0}
                    >
                      {sendingTrial ? (
                        <Loader2 className="size-3.5 motion-safe:animate-spin" />
                      ) : (
                        <Send className="size-3.5" />
                      )}
                      {t('settings.backends.addAssistant.trialSend')}
                    </Button>
                  </div>
                  {trialMessageError && (
                    <p role="status" className="text-[12px] leading-relaxed text-gold-ink">
                      {errorSentence(trialMessageError)}
                    </p>
                  )}
                </div>
              )}

              {!isEdit && (
                <div className="mt-auto shrink-0">
                  <PermissionNote />
                </div>
              )}
            </div>
          )}

          {/* Stage: Trial message received & ready to save */}
          {stage === 'trial-reply' && trialExchange && (
            <div key="trial-reply" className="add-assistant-stage">
              <div className="flex shrink-0 items-center justify-between gap-3 rounded-xl border border-edge bg-surface-2/60 px-3.5 py-2.5">
                <div className="flex min-w-0 items-center gap-2.5">
                  <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-cyan-soft text-cyan-ink">
                    <Terminal className="size-4" />
                  </span>
                  <div className="min-w-0">
                    <p className="truncate text-[13px] font-semibold text-foreground">{activeName}</p>
                    <p className="truncate font-mono text-[11px] text-muted">{activeCommand}</p>
                  </div>
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  className="min-h-[36px] px-2.5"
                  onClick={handleEditDetails}
                  disabled={saving}
                >
                  {t('settings.backends.addAssistant.editAction')}
                </Button>
              </div>

              {verifiedTickLabels.length > 0 && (
                <div className="flex shrink-0 flex-wrap gap-x-4 gap-y-2 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0">
                  {verifiedTickLabels.map((label) => (
                    <div key={label} className="flex items-center gap-1.5 text-[12px] font-medium text-foreground">
                      <span className="flex size-4 shrink-0 items-center justify-center rounded-full bg-mint-soft text-mint-ink">
                        <Check className="size-3 stroke-[2.5]" />
                      </span>
                      <span>{label}</span>
                    </div>
                  ))}
                </div>
              )}

              <div className="flex shrink-0 flex-col gap-3 rounded-xl border border-mint/35 bg-surface px-4 py-3.5 shadow-elevation-0">
                <div className="flex items-center justify-between text-[11px] text-muted">
                  <span className="font-medium text-foreground">
                    {t('settings.backends.addAssistant.trialCardTitle')}
                  </span>
                  <span className="font-mono text-mint-ink">
                    {formatTrialDuration(trialExchange.durationMs)}
                  </span>
                </div>
                <div className="flex flex-col gap-2.5 text-[12.5px] leading-relaxed">
                  <div className="self-end rounded-xl rounded-br-sm bg-field px-3 py-2 text-foreground">
                    {trialExchange.prompt}
                  </div>
                  <div className="self-start whitespace-pre-wrap break-words rounded-xl rounded-bl-sm border border-edge bg-surface-2 px-3 py-2 text-foreground">
                    {trialExchange.reply}
                  </div>
                </div>
              </div>

              {!isEdit && (
                <div className="mt-auto shrink-0">
                  <PermissionNote />
                </div>
              )}
            </div>
          )}
        </div>

        {/* Fixed footer — secondary button is always Cancel; hidden while Configure's remove confirmation is open */}
        {!(isEdit && stage === 'pick' && confirmRemove) && (
          <div className="flex shrink-0 items-center justify-end gap-2.5 border-t border-border bg-popover px-6 py-4 max-md:px-5 max-md:pb-[calc(1rem+env(safe-area-inset-bottom))]">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={handleClose}
              disabled={saving || removing}
            >
              {t('common.cancel')}
            </Button>

            {stage === 'pick' ? (
              canSaveDirectlyInEdit ? (
                <Button
                  type="button"
                  variant="brand"
                  size="sm"
                  onClick={() => void handleSave()}
                  disabled={saving || removing}
                >
                  {saving && <Loader2 className="size-3.5 motion-safe:animate-spin" />}
                  {t('settings.backends.addAssistant.saveAction')}
                </Button>
              ) : (
                <Button
                  type="button"
                  variant="brand"
                  size="sm"
                  onClick={() => void runProbe()}
                  disabled={!canSubmitProbe}
                >
                  {t('settings.backends.addAssistant.testAction')}
                </Button>
              )
            ) : stage === 'trying' ? (
              <Button type="button" variant="brand" size="sm" disabled>
                <Loader2 className="size-3.5 motion-safe:animate-spin" />
                {t('settings.backends.addAssistant.testingAction')}
              </Button>
            ) : stage === 'error' || needsSignIn ? (
              <Button
                type="button"
                variant="brand"
                size="sm"
                onClick={() => void runProbe()}
                disabled={!canSubmitProbe}
              >
                {t('settings.backends.addAssistant.retryAction')}
              </Button>
            ) : (
              <Button
                type="button"
                variant="brand"
                size="sm"
                onClick={() => void handleSave()}
                disabled={!canSaveAfterTrial || saving || sendingTrial}
              >
                {saving && <Loader2 className="size-3.5 motion-safe:animate-spin" />}
                {t('settings.backends.addAssistant.saveAction')}
              </Button>
            )}
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
};
