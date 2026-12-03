import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, Info, Loader2, Play, Settings2, Terminal } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useApi } from '@/context/ApiContext';
import {
  assistantErrorKeyFrom,
  formatTrialDuration,
  isTrialMessageOnlyError,
  type CustomAssistant,
  type TrialErrorKey,
  type TrialResult,
} from '@/lib/customAssistants';

import { SettingsResourceRow, ToggleSwitch } from '../SettingsPrimitives';
import { CapabilityResultCard, type CapabilitySnapshot } from './CapabilityResultCard';
import './add-assistant.css';

const EMPTY_SNAPSHOT: CapabilitySnapshot = {
  canConverse: null,
  canResume: null,
  offersModels: null,
  signIn: null,
};

/**
 * One user-added ACP assistant card inside Settings › Backends, using the exact same
 * `SettingsResourceRow` layout as built-in backends: status badge, enable switch,
 * inline `Test` button, and `Configure` button (which opens the shared dialog in edit mode).
 */
export const CustomAssistantRow: React.FC<{
  assistant: CustomAssistant;
  onToggle: (assistant: CustomAssistant, enabled: boolean) => void;
  onConfigure: (assistant: CustomAssistant) => void;
}> = ({ assistant, onToggle, onConfigure }) => {
  const { t } = useTranslation();
  const api = useApi();

  const [testing, setTesting] = useState(false);
  const [panelOpen, setPanelOpen] = useState(false);
  const [snapshot, setSnapshot] = useState<CapabilitySnapshot>(EMPTY_SNAPSHOT);
  const [lastResult, setLastResult] = useState<TrialResult | null>(null);
  const [networkError, setNetworkError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const runInlineTest = async () => {
    if (testing) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    setPanelOpen(true);
    setTesting(true);
    setSnapshot(EMPTY_SNAPSHOT);
    setLastResult(null);
    setNetworkError(null);

    try {
      const result = await api.trialCustomAssistant(
        {
          command: assistant.command,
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
      setLastResult(result);
      setSnapshot({
        canConverse: result.can_converse,
        canResume: result.can_resume,
        offersModels: result.offers_models,
        signIn: result.sign_in,
      });
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      const key = assistantErrorKeyFrom(err);
      setNetworkError(errorTextFor(key ?? 'connection_failed'));
    } finally {
      if (mountedRef.current) setTesting(false);
      if (abortRef.current === controller) abortRef.current = null;
    }
  };

  const errorTextFor = (key: TrialErrorKey, commandName?: string | null): string => {
    if (key === 'command_not_found') {
      return t('settings.backends.addAssistant.notFoundTitle', {
        command: commandName || assistant.command.split(/\s+/)[0] || assistant.command,
      });
    }
    if (isTrialMessageOnlyError(key)) {
      return t('settings.backends.addAssistant.errors.connection_failed');
    }
    switch (key) {
      case 'unsupported_protocol':
        return t('settings.backends.addAssistant.errors.unsupported_protocol');
      case 'session_failed':
        return t('settings.backends.addAssistant.errors.session_failed');
      case 'timed_out':
        return t('settings.backends.addAssistant.errors.timed_out');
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

  const showErrorCard = Boolean(
    !testing &&
      (networkError ||
        (lastResult?.error && lastResult.error !== 'needs_sign_in' && lastResult.sign_in !== 'needs_sign_in')),
  );

  return (
    <SettingsResourceRow
      icon={Terminal}
      tileClassName="bg-cyan-soft"
      iconClassName="text-cyan-ink"
      title={assistant.name}
      detail={
        <span className="inline-flex flex-wrap items-center gap-x-1.5">
          <span>{t('settings.backends.addAssistant.localCommand')}</span>
          <span className="font-mono text-[11px] before:mr-1.5 before:font-sans before:content-['·']">
            {assistant.command}
          </span>
        </span>
      }
      actions={
        <>
          <Badge variant={assistant.enabled ? 'success' : 'secondary'}>
            <span
              className={
                assistant.enabled
                  ? 'size-1.5 rounded-full bg-mint'
                  : 'size-1.5 rounded-full bg-muted/60'
              }
            />
            {assistant.enabled
              ? t('onboarding.setup.enabled')
              : t('settings.backends.addAssistant.statusDisabled')}
          </Badge>
          <ToggleSwitch
            enabled={assistant.enabled}
            label={t('onboarding.setup.enableNamed', { name: assistant.name }) as string}
            onClick={() => onToggle(assistant, !assistant.enabled)}
          />
          <Button
            type="button"
            variant="secondary"
            size="xs"
            onClick={() => void runInlineTest()}
            disabled={testing}
          >
            {testing ? (
              <Loader2 className="size-3 motion-safe:animate-spin" />
            ) : (
              <Play className="size-3" />
            )}
            {t('settings.backends.addAssistant.rowTestAction')}
          </Button>
          <Button
            type="button"
            variant="secondary"
            size="xs"
            onClick={() => onConfigure(assistant)}
          >
            <Settings2 className="size-3.5" />
            {t('settings.backends.configure')}
            <ChevronRight className="size-3.5" />
          </Button>
        </>
      }
      footer={
        panelOpen ? (
          <div className="add-assistant-disclose pt-2" data-open="true">
            <div className="add-assistant-disclose-inner flex flex-col gap-2.5">
              {showErrorCard ? (
                <div
                  role="status"
                  className="flex items-start gap-2.5 rounded-xl border border-gold/35 bg-gold/[0.06] px-4 py-3 text-[12.5px] leading-relaxed text-foreground"
                >
                  <Info className="mt-0.5 size-4 shrink-0 text-gold-ink" aria-hidden="true" />
                  <span>
                    {networkError ||
                      (lastResult?.error
                        ? errorTextFor(lastResult.error, lastResult.command_name)
                        : t('settings.backends.addAssistant.errors.connection_failed'))}
                  </span>
                </div>
              ) : (
                <CapabilityResultCard snapshot={snapshot} checking={testing} />
              )}

              {!testing && lastResult?.reply && !lastResult.error && (
                <div className="flex items-start justify-between gap-3 rounded-lg border border-edge bg-surface-2 px-3 py-2 text-[12px] text-foreground">
                  <span className="min-w-0 flex-1 break-words">{lastResult.reply}</span>
                  <span className="shrink-0 font-mono text-[11px] text-mint-ink">
                    {formatTrialDuration(lastResult.duration_ms)}
                  </span>
                </div>
              )}
            </div>
          </div>
        ) : undefined
      }
    />
  );
};
