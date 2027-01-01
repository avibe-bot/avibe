// Settings › Experimental › Voice hardware (ui/design settings/cores3/*,
// docs/plans/cores3-experimental-settings.md). The Owner pairs voice hardware by typing the six
// digits it shows. Opening the page only reads status: nothing listens until the Owner turns the
// connection point on, and every change is an explicit press. The page never polls, never names
// a device, and never shows a credential or a code it did not receive from the person typing it.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link, Navigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, ArrowLeft, Check, ChevronDown, ChevronRight, Cpu, Download, Loader2, MonitorX, RefreshCw } from 'lucide-react';
import clsx from 'clsx';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { CopyButton } from '@/components/ui/copy-button';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { SETTINGS_LANDING_PATH } from '@/lib/adminNavigation';
import { CompactSelect, SettingsPanel, SettingsRow, ToggleSwitch } from '../SettingsPrimitives';
import { SettingsPageShell } from '../SettingsPageShell';
import {
  VoiceboxApiError, voiceboxApi, type VoiceboxBot, type VoiceboxInstallJob, type VoiceboxInstallStep, type VoiceboxStatus,
} from './voiceboxApi';

export const EXPERIMENTAL_PATH = '/settings/experimental';
export const VOICEBOX_PATH = `${EXPERIMENTAL_PATH}/voicebox`;
const DIGITS = 6;

type Installed = Extract<VoiceboxStatus, { installed: true }>;

/** The Owner-only row on the Experimental list. A pairing is the list-level "On" state; opening
 *  the row only navigates to the page and never changes the connection point or feature state. */
export function VoiceboxExperimentRow() {
  const { t } = useTranslation();
  const [status, setStatus] = useState<VoiceboxStatus | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let live = true;
    voiceboxApi.get().then((next) => { if (live) setStatus(next); }, () => { if (live) setFailed(true); });
    return () => { live = false; };
  }, []);
  const unsupported = status?.plugin.state === 'unsupported';
  const paired = status?.installed === true && status.paired;
  return (
    <Link
      to={VOICEBOX_PATH}
      data-experiment="voicebox"
      aria-busy={status === null && !failed}
      className="flex min-h-16 items-center gap-3 border-t border-border px-4 py-3.5 hover:bg-surface-wash md:px-5"
    >
      <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
        <Cpu aria-hidden className="size-4 text-mint-ink" />
      </span>
      <span className={clsx('flex min-w-0 flex-1 flex-col gap-1', paired && 'md:grid md:grid-cols-[minmax(0,1fr)_auto] md:gap-x-3')}>
        <span className="flex flex-wrap items-center justify-between gap-2 md:contents">
          <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.voicebox.title')}</span>
          {paired && <Badge variant="success" className="shrink-0 font-mono md:col-start-2 md:row-span-2 md:row-start-1 md:self-center">{t('settings.experimental.voicebox.paired.on')}</Badge>}
        </span>
        <span className="text-[12px] leading-relaxed text-muted md:col-start-1 md:row-start-2">
          {unsupported ? t('settings.experimental.voicebox.row.unsupported') : t('settings.experimental.voicebox.summary')}
        </span>
        {status === null && !failed && (
          <span role="status" className="text-[12px] text-muted">{t('settings.experimental.voicebox.row.loading')}</span>
        )}
        {failed && <span role="alert" className="text-[12px] text-destructive">{t('settings.experimental.voicebox.row.loadFailed')}</span>}
      </span>
      <ChevronRight aria-hidden className="size-4 shrink-0 text-muted" />
    </Link>
  );
}

const ERROR_KEYS = {
  no_lan_address: 'settings.experimental.voicebox.errors.noLanAddress',
  occupied: 'settings.experimental.voicebox.errors.occupied',
  stop_device_before_target_change: 'settings.experimental.voicebox.errors.stopFirst',
  binding_changed: 'settings.experimental.voicebox.errors.bindingChanged',
  listener_failed: 'settings.experimental.voicebox.errors.listenerFailed',
  stop_listener_first: 'settings.experimental.voicebox.errors.stopListenerFirst',
  plugin_unsupported: 'settings.experimental.voicebox.errors.pluginUnsupported',
  state_unavailable: 'settings.experimental.voicebox.errors.stateUnavailable',
  voice_hardware_off: 'settings.experimental.voicebox.errors.switchedOff',
  plugin_not_installed: 'settings.experimental.voicebox.errors.pluginNotInstalled',
  busy: 'settings.experimental.voicebox.errors.busy',
  listener_still_running: 'settings.experimental.voicebox.errors.listenerStillRunning',
  listener_unconfirmed: 'settings.experimental.voicebox.errors.listenerUnconfirmed',
  caller_unverified: 'settings.experimental.voicebox.errors.callerUnverified',
  listener_not_desired: 'settings.experimental.voicebox.errors.listenerNotDesired',
  listener_unverified: 'settings.experimental.voicebox.errors.listenerUnverified',
  listener_already_running: 'settings.experimental.voicebox.errors.listenerAlreadyRunning',
} as const;
// Outcomes whose real state may differ from what the page last showed: re-read it.
const RELOAD_CODES = new Set([
  'binding_changed', 'occupied', 'state_unavailable', 'listener_unconfirmed', 'caller_unverified',
  'listener_not_desired', 'listener_unverified', 'listener_already_running',
]);
type ErrorKey = (typeof ERROR_KEYS)[keyof typeof ERROR_KEYS] | 'settings.experimental.voicebox.errors.generic';

function errorKey(error: unknown): ErrorKey {
  const code = error instanceof VoiceboxApiError ? error.code : '';
  return (ERROR_KEYS as Record<string, ErrorKey>)[code] ?? 'settings.experimental.voicebox.errors.generic';
}

/** One real input per digit; typing advances, Backspace goes back, a pasted code fills all six. */
function CodeInput({ digits, onChange, invalid, disabled }: {
  digits: string[];
  onChange: (next: string[]) => void;
  invalid: boolean;
  disabled: boolean;
}) {
  const { t } = useTranslation();
  const refs = useRef<Array<HTMLInputElement | null>>([]);
  const fill = (start: number, text: string) => {
    const incoming = text.replace(/\D/g, '').slice(0, DIGITS - start).split('');
    if (incoming.length === 0) return;
    const next = [...digits];
    incoming.forEach((digit, offset) => { next[start + offset] = digit; });
    onChange(next);
    refs.current[Math.min(start + incoming.length, DIGITS - 1)]?.focus();
  };
  return (
    <div className="flex gap-2" role="group" aria-label={t('settings.experimental.voicebox.pair.codeLabel')}>
      {digits.map((digit, index) => (
        <input
          key={index}
          ref={(element) => { refs.current[index] = element; }}
          value={digit}
          disabled={disabled}
          inputMode="numeric"
          autoComplete={index === 0 ? 'one-time-code' : 'off'}
          pattern="[0-9]*"
          maxLength={DIGITS}
          aria-label={t('settings.experimental.voicebox.pair.digitLabel', { n: index + 1 })}
          aria-invalid={invalid || undefined}
          className={clsx(
            'h-12 w-12 min-w-0 shrink rounded-lg border text-center text-lg font-semibold tabular-nums text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            invalid ? 'border-pink/45 bg-pink/[0.06]' : 'border-edge bg-field',
          )}
          onFocus={(event) => event.target.select()}
          onChange={(event) => {
            const value = event.target.value.replace(/\D/g, '');
            if (value === '') {
              const next = [...digits];
              next[index] = '';
              onChange(next);
            } else if (digit !== '' && value.length === 2) {
              // One key typed into a filled box replaces its digit; it never spills into the next.
              fill(index, value[0] === digit ? value[1] : value[0]);
            } else {
              fill(index, value);  // A typed digit, or a whole code from autofill.
            }
          }}
          onKeyDown={(event) => {
            if (event.key === 'Backspace' && digit === '' && index > 0) {
              refs.current[index - 1]?.focus();
            }
          }}
          onPaste={(event) => {
            event.preventDefault();
            fill(index, event.clipboardData.getData('text'));
          }}
        />
      ))}
    </div>
  );
}

function BotPicker({ bots, value, onChange, disabled }: {
  bots: VoiceboxBot[];
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <CompactSelect
      className="w-full md:w-[190px]"
      value={value}
      disabled={disabled}
      onChange={(event) => onChange(event.target.value)}
      aria-label={t('settings.experimental.voicebox.whoAnswers.title')}
    >
      {bots.map((bot) => <option key={bot.id} value={bot.id}>{bot.name}</option>)}
    </CompactSelect>
  );
}

function OtaAddress({ address }: { address: string | null }) {
  const { t } = useTranslation();
  if (!address) {
    return <p className="text-xs leading-relaxed text-muted">{t('settings.experimental.voicebox.guide.addressOff')}</p>;
  }
  return (
    <div className="flex items-center gap-2">
      {/* Wraps, never truncates: the one string the owner must get exactly right on another device. */}
      <code className="min-w-0 flex-1 break-all rounded-md border border-edge bg-field px-3 py-2 font-mono text-xs text-foreground">{address}</code>
      <CopyButton value={address} label={null} className="min-h-11 min-w-11" aria-label={t('settings.experimental.voicebox.guide.copyOta')} />
    </div>
  );
}

function BoardGuide({ address }: { address: string | null }) {
  const { t } = useTranslation();
  const step = 'flex gap-3 text-xs leading-relaxed text-muted';
  const num = 'grid size-5 shrink-0 place-items-center rounded-full bg-field text-[11px] font-semibold text-foreground';
  return (
    <details className="group rounded-lg border border-border bg-surface px-5 py-4" data-voicebox="guide">
      <summary className="flex cursor-pointer list-none items-center gap-1.5 text-sm font-medium text-mint-ink">
        <ChevronDown aria-hidden className="size-4 transition-transform group-open:rotate-180" />
        {t('settings.experimental.voicebox.guide.summary')}
      </summary>
      <div className="mt-4 flex flex-col gap-4">
        <div className={step}><span className={num}>{1}</span><span>{t('settings.experimental.voicebox.guide.step1')}</span></div>
        <div className={step}>
          <span className={num}>{2}</span>
          <span>
            {t('settings.experimental.voicebox.guide.step2')}
            <span className="mt-1 block text-[11px]">{t('settings.experimental.voicebox.guide.notTheCode')}</span>
          </span>
        </div>
        <div className="flex flex-col gap-2">
          <div className={step}><span className={num}>{3}</span><span>{t('settings.experimental.voicebox.guide.step3')}</span></div>
          <div className="ml-8"><OtaAddress address={address} /></div>
        </div>
        <div className={step}><span className={num}>{4}</span><span>{t('settings.experimental.voicebox.guide.step4')}</span></div>
      </div>
    </details>
  );
}

function PairPanel({ status, busy, run }: {
  status: Installed;
  busy: boolean;
  run: (action: () => Promise<VoiceboxStatus>) => Promise<boolean>;
}) {
  const { t } = useTranslation();
  const [digits, setDigits] = useState<string[]>(() => Array(DIGITS).fill(''));
  const [bot, setBot] = useState(() => status.bots[0]?.id ?? '');
  const [codeError, setCodeError] = useState<'wrong' | 'tooMany' | null>(null);
  const code = digits.join('');
  const bind = async () => {
    setCodeError(null);
    try {
      await run(() => voiceboxApi.bind(code, bot, status.model));
    } catch (error) {
      const failed = error instanceof VoiceboxApiError ? error.code : '';
      if (failed === 'wrong_or_expired' || failed === 'too_many_attempts') {
        setCodeError(failed === 'wrong_or_expired' ? 'wrong' : 'tooMany');  // Digits stay visible.
        return;
      }
      throw error;
    }
  };
  return (
    <>
      <SettingsPanel
        title={t('settings.experimental.voicebox.pair.title')}
        description={t(status.running ? 'settings.experimental.voicebox.pair.descriptionOn' : 'settings.experimental.voicebox.pair.descriptionOff')}
        descriptionFullWidth
      >
        {/* The code box comes first: an owner who already has digits finishes without reading on. */}
        {status.running ? (
          <form
            className="flex flex-col gap-3 px-5 py-4"
            onSubmit={(event) => { event.preventDefault(); void bind().catch(() => undefined); }}
          >
            <CodeInput digits={digits} onChange={(next) => { setDigits(next); setCodeError(null); }} invalid={codeError !== null} disabled={busy} />
            {/* Always in flow, so an error never moves Bind out from under a finger. */}
            <p role={codeError ? 'alert' : undefined} className={clsx('min-h-4 text-xs leading-relaxed', codeError ? 'text-pink-ink' : 'text-muted')}>
              {t(codeError === 'wrong'
                ? 'settings.experimental.voicebox.pair.wrong'
                : codeError === 'tooMany' ? 'settings.experimental.voicebox.pair.tooMany' : 'settings.experimental.voicebox.pair.hint')}
            </p>
            {/* Read before the press: from then on, whoever speaks near the device speaks as the owner. */}
            <p className="text-xs leading-relaxed text-muted">{t('settings.experimental.voicebox.paired.separateHint')}</p>
            <Button type="submit" variant="brand" className="min-h-11 w-fit" disabled={busy || code.length !== DIGITS || !bot}>
              {t('settings.experimental.voicebox.pair.bind')}
            </Button>
          </form>
        ) : (
          <div className="flex flex-col gap-3 px-5 py-4">
            <p className="text-xs leading-relaxed text-muted">{t('settings.experimental.voicebox.pair.turnOnNote')}</p>
            <Button variant="brand" className="min-h-11 w-fit" disabled={busy} onClick={() => { void run(() => voiceboxApi.setListener('start', status.model)).catch(() => undefined); }}>
              {t('settings.experimental.voicebox.pair.turnOn')}
            </Button>
          </div>
        )}
        <SettingsRow
          title={t('settings.experimental.voicebox.whoAnswers.title')}
          description={t('settings.experimental.voicebox.whoAnswers.description')}
          control={<BotPicker bots={status.bots} value={bot} onChange={setBot} disabled={busy} />}
        />
        {status.running && (
          <div className="flex flex-wrap items-center gap-3 px-5 py-4">
            <p className="text-xs leading-relaxed text-muted">{t('settings.experimental.voicebox.pair.onNote')}</p>
            <Button variant="secondary" className="ml-auto min-h-11" disabled={busy} onClick={() => { void run(() => voiceboxApi.setListener('stop', status.model)).catch(() => undefined); }}>
              {t('settings.experimental.voicebox.pair.turnOff')}
            </Button>
          </div>
        )}
      </SettingsPanel>
      <BoardGuide address={status.ota_address} />
    </>
  );
}

function DevicePanel({ status, busy, run }: {
  status: Installed & { binding: NonNullable<Installed['binding']> };
  busy: boolean;
  run: (action: () => Promise<VoiceboxStatus>) => Promise<boolean>;
}) {
  const { t } = useTranslation();
  const [confirming, setConfirming] = useState<string | null>(null);
  const binding = status.binding;
  const botName = status.bots.find((bot) => bot.id === binding.bot)?.name ?? binding.bot;
  return (
    <>
      <SettingsPanel title={t('settings.experimental.voicebox.paired.title')}>
        <SettingsRow
          title={status.models.find((model) => model.id === binding.model)?.name ?? t('settings.experimental.voicebox.paired.deviceName')}
          description={t('settings.experimental.voicebox.paired.recordNote')}
          meta={binding.device_id}
        />
        <SettingsRow
          title={t('settings.experimental.voicebox.paired.connectionTitle')}
          description={t(status.running ? 'settings.experimental.voicebox.paired.connectionOn' : 'settings.experimental.voicebox.paired.connectionOff')}
          control={status.running
            ? <Badge variant="success">{t('settings.experimental.voicebox.paired.on')}</Badge>
            : <Badge variant="secondary">{t('settings.experimental.voicebox.paired.off')}</Badge>}
        />
        <SettingsRow
          title={t('settings.experimental.voicebox.whoAnswers.title')}
          description={t(status.running ? 'settings.experimental.voicebox.whoAnswers.stopFirst' : 'settings.experimental.voicebox.whoAnswers.description')}
          control={(
            <BotPicker
              bots={status.bots.some((bot) => bot.id === binding.bot) ? status.bots : [...status.bots, { id: binding.bot, name: botName }]}
              value={binding.bot}
              disabled={busy || status.running}
              onChange={(next) => { void run(() => voiceboxApi.target(next, status.model)).catch(() => undefined); }}
            />
          )}
        />
        <SettingsRow
          title={t('settings.experimental.voicebox.paired.otaTitle')}
          description={status.ota_address ? undefined : t('settings.experimental.voicebox.guide.addressOff')}
          meta={status.ota_address ?? undefined}
          inlineControl={Boolean(status.ota_address)}
          control={status.ota_address
            ? <CopyButton value={status.ota_address} label={null} className="min-h-11 min-w-11" aria-label={t('settings.experimental.voicebox.guide.copyOta')} />
            : undefined}
        />
        <div className="flex flex-wrap items-center gap-3 px-5 py-4">
          {status.running
            ? <Button variant="secondary" className="min-h-11" disabled={busy} onClick={() => { void run(() => voiceboxApi.setListener('stop', status.model)).catch(() => undefined); }}>{t('settings.experimental.voicebox.paired.stop')}</Button>
            : <Button variant="brand" className="min-h-11" disabled={busy} onClick={() => { void run(() => voiceboxApi.setListener('start', status.model)).catch(() => undefined); }}>{t('settings.experimental.voicebox.paired.turnOn')}</Button>}
          <Button
            variant="destructive-soft"
            className="ml-auto min-h-11"
            disabled={busy || !status.can_unpair}
            title={status.can_unpair ? undefined : t('settings.experimental.voicebox.paired.cannotUnpair')}
            onClick={() => setConfirming(binding.binding_id)}
          >
            {t('settings.experimental.voicebox.paired.unpair')}
          </Button>
        </div>
        {!status.can_unpair && (
          <p className="px-5 pb-4 text-[11px] leading-relaxed text-muted">{t('settings.experimental.voicebox.paired.cannotUnpair')}</p>
        )}
      </SettingsPanel>
      <div className="flex flex-col gap-1 text-[11px] leading-relaxed text-muted">
        <p>{t('settings.experimental.voicebox.paired.restartHint')}</p>
        <p>{t('settings.experimental.voicebox.paired.separateHint')}</p>
      </div>
      <ConfirmDialog
        open={confirming !== null}
        onOpenChange={(open) => { if (!open) setConfirming(null); }}
        title={t('settings.experimental.voicebox.paired.unpair')}
        description={t('settings.experimental.voicebox.paired.unpairBody')}
        confirmLabel={t('settings.experimental.voicebox.paired.unpair')}
        cancelLabel={t('settings.experimental.voicebox.paired.keep')}
        destructive
        onConfirm={async () => {
          // Bound to the binding the dialog was opened for; a changed binding fails, never another.
          const target = confirming;
          setConfirming(null);
          if (target) await run(() => voiceboxApi.unpair(target, status.model)).catch(() => undefined);
        }}
      />
    </>
  );
}

const INSTALL_ERRORS = {
  offline: 'settings.experimental.voicebox.install.errors.offline',
  verify_failed: 'settings.experimental.voicebox.install.errors.verifyFailed',
  disk_full: 'settings.experimental.voicebox.install.errors.diskFull',
  no_write_access: 'settings.experimental.voicebox.install.errors.noWriteAccess',
  signature_rejected: 'settings.experimental.voicebox.install.errors.signatureRejected',
  unavailable: 'settings.experimental.voicebox.install.errors.unavailable',
  busy: 'settings.experimental.voicebox.install.errors.busy',
} as const;
type InstallErrorKey = (typeof INSTALL_ERRORS)[keyof typeof INSTALL_ERRORS] | 'settings.experimental.voicebox.install.errors.failed';
const installErrorKey = (code: string | null): InstallErrorKey =>
  (INSTALL_ERRORS as Record<string, InstallErrorKey>)[code ?? ''] ?? 'settings.experimental.voicebox.install.errors.failed';

const STEP_KEYS = {
  download: 'settings.experimental.voicebox.install.steps.download',
  verify: 'settings.experimental.voicebox.install.steps.verify',
  enable: 'settings.experimental.voicebox.install.steps.enable',
} as const;

function InstallSteps({ steps, current, failed }: { steps: VoiceboxInstallStep[]; current: number; failed: boolean }) {
  const { t } = useTranslation();
  return (
    <ol className="flex flex-col gap-2.5">
      {steps.map((step, index) => {
        const done = index < current;
        const active = index === current && !failed;
        const broken = index === current && failed;
        return (
          <li key={step} className="flex items-center gap-2.5 text-[13px]">
            <span
              className={clsx(
                'grid size-5 shrink-0 place-items-center rounded-full border',
                done && 'border-mint/50 bg-mint/15 text-mint-ink',
                active && 'border-mint/50 text-mint-ink',
                broken && 'border-destructive/40 bg-destructive/10 text-destructive-ink',
                !done && !active && !broken && 'border-edge text-muted',
              )}
            >
              {done ? <Check aria-hidden className="size-3" />
                : active ? <Loader2 aria-hidden className="size-3 animate-spin" />
                  : broken ? <AlertTriangle aria-hidden className="size-3" />
                    : <span className="text-[10px]">{index + 1}</span>}
            </span>
            <span className={clsx(done || active ? 'text-foreground' : broken ? 'text-destructive-ink' : 'text-muted')}>
              {t(STEP_KEYS[step])}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

/** Installs the selected model's plugin on the computer running Avibe, on this page: a press, the
 *  steps as they happen, one plain reason when it fails, and a retry. Success re-reads status, which
 *  shows pairing next. */
function InstallPanel({ status, onInstalled }: { status: VoiceboxStatus; onInstalled: () => void }) {
  const { t } = useTranslation();
  const [job, setJob] = useState<VoiceboxInstallJob | null>(null);
  const [error, setError] = useState<string | null>(null);
  const live = useRef(true);
  // Set on every setup, not only at creation: StrictMode replays cleanup and setup in development.
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  const shipped = status.plugin.source === 'shipped';
  const steps: VoiceboxInstallStep[] = shipped ? ['verify', 'enable'] : ['download', 'verify', 'enable'];
  const installing = job?.status === 'running';
  const failed = error !== null;
  const current = Math.max(0, job?.step ? steps.indexOf(job.step) : 0);
  const modelName = status.models.find((model) => model.id === status.model)?.name ?? status.model;

  const start = async () => {
    setError(null);
    try {
      let next = await voiceboxApi.installPlugin(status.model);
      if (live.current) setJob(next);
      while (live.current && next.status === 'running') {
        await new Promise((resolve) => window.setTimeout(resolve, 400));
        next = await voiceboxApi.pluginJob(next.job_id);
        if (live.current) setJob(next);
      }
      if (!live.current) return;
      if (next.status === 'succeeded') onInstalled();
      else setError(next.error ?? 'failed');
    } catch (failure) {
      if (!live.current) return;
      // Polling stopped: nothing is running here any more, so the retry must be available.
      setJob(null);
      setError(failure instanceof VoiceboxApiError ? failure.code : 'failed');
    }
  };

  return (
    <SettingsPanel
      variant="preference"
      title={t(failed ? 'settings.experimental.voicebox.install.failedTitle' : 'settings.experimental.voicebox.install.title')}
      description={t('settings.experimental.voicebox.install.description', { model: modelName })}
    >
      <div className="flex w-full flex-col gap-4">
        {installing && (
          <div className="flex flex-col gap-2">
            <div className="flex items-center justify-between text-[12px] text-muted">
              <span>{t('settings.experimental.voicebox.install.running', { step: t(STEP_KEYS[steps[current]]) })}</span>
              <span className="font-mono">{t('settings.experimental.voicebox.install.progress', { done: current + 1, total: steps.length })}</span>
            </div>
            <div
              className="h-1.5 w-full overflow-hidden rounded-full bg-field"
              role="progressbar"
              aria-valuemin={0}
              aria-valuemax={steps.length}
              aria-valuenow={current + 1}
            >
              <div className="h-full rounded-full bg-mint transition-[width]" style={{ width: `${((current + 1) / steps.length) * 100}%` }} />
            </div>
          </div>
        )}
        {failed && (
          <div role="alert" className="flex items-start gap-2.5 rounded-lg border border-destructive/30 bg-destructive/8 px-3.5 py-3 text-[12px] leading-relaxed text-destructive-ink">
            <AlertTriangle aria-hidden className="mt-0.5 size-4 shrink-0" />
            <span>{t(installErrorKey(error))}</span>
          </div>
        )}
        {(installing || failed) && <InstallSteps steps={steps} current={current} failed={failed} />}
        <div className="flex flex-wrap items-center gap-3">
          <Button variant="brand" className="min-h-11" disabled={installing} onClick={() => { void start(); }} data-voicebox="install">
            {installing ? <Loader2 aria-hidden className="animate-spin" /> : failed ? <RefreshCw aria-hidden /> : <Download aria-hidden />}
            {t(installing ? 'settings.experimental.voicebox.install.installing'
              : failed ? 'settings.experimental.voicebox.install.retry' : 'settings.experimental.voicebox.install.action')}
          </Button>
        </div>
        <p className="text-[11px] leading-relaxed text-muted">
          {shipped
            ? t('settings.experimental.voicebox.install.whereShipped', { host: status.host_name })
            : t('settings.experimental.voicebox.install.whereDownload', {
              host: status.host_name,
              size: Math.max(1, Math.round((status.plugin.download_size ?? 0) / (1024 * 1024))),
            })}
        </p>
      </div>
    </SettingsPanel>
  );
}

function SwitchPanel({ busy, run }: { busy: boolean; run: (action: () => Promise<VoiceboxStatus>) => Promise<boolean> }) {
  const { t } = useTranslation();
  return (
    <SettingsPanel
      variant="preference"
      title={t('settings.experimental.voicebox.switch.title')}
      description={t('settings.experimental.voicebox.switch.description')}
      actions={(
        <ToggleSwitch
          enabled={false}
          disabled={busy}
          onClick={() => { void run(() => voiceboxApi.setEnabled(true)).catch(() => undefined); }}
          label={t('settings.experimental.voicebox.switch.label')}
        />
      )}
    />
  );
}

function UnsupportedPanel() {
  const { t } = useTranslation();
  return (
    <SettingsPanel
      variant="preference"
      title={t('settings.experimental.voicebox.unsupported.title')}
      description={t('settings.experimental.voicebox.unsupported.description')}
    >
      <div className="flex items-center gap-2.5 rounded-lg border border-edge bg-field px-3.5 py-3 text-[12px] text-muted">
        <MonitorX aria-hidden className="size-4 shrink-0" />
        {t('settings.experimental.voicebox.unsupported.hint')}
      </div>
    </SettingsPanel>
  );
}

/** "Hardware model": an ordinary dropdown, even with one model; the page below follows it. */
function ModelPicker({ status, busy, onChange }: { status: VoiceboxStatus; busy: boolean; onChange: (model: string) => void }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:gap-3">
      <label htmlFor="voice-hardware-model" className="text-[13px] font-medium text-foreground">
        {t('settings.experimental.voicebox.model.label')}
      </label>
      <CompactSelect
        id="voice-hardware-model"
        className="w-full sm:w-64"
        value={status.model}
        disabled={busy}
        onChange={(event) => onChange(event.target.value)}
      >
        {status.models.map((model) => <option key={model.id} value={model.id}>{model.name}</option>)}
      </CompactSelect>
    </div>
  );
}

/** The plugin found its key without its pairing record and refuses everything until reset. */
function ResetPanel({ status, busy, run }: {
  status: Installed;
  busy: boolean;
  run: (action: () => Promise<VoiceboxStatus>) => Promise<boolean>;
}) {
  const { t } = useTranslation();
  const [confirming, setConfirming] = useState(false);
  return (
    <SettingsPanel
      title={t('settings.experimental.voicebox.reset.title')}
      description={t('settings.experimental.voicebox.reset.description')}
      descriptionFullWidth
    >
      <div className="flex flex-wrap items-center gap-3 px-5 py-4">
        {status.running && (
          <Button variant="secondary" className="min-h-11" disabled={busy} onClick={() => { void run(() => voiceboxApi.setListener('stop', status.model)).catch(() => undefined); }}>
            {t('settings.experimental.voicebox.pair.turnOff')}
          </Button>
        )}
        <Button variant="destructive-soft" className="min-h-11" disabled={busy || status.running} onClick={() => setConfirming(true)}>
          {t('settings.experimental.voicebox.reset.action')}
        </Button>
      </div>
      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title={t('settings.experimental.voicebox.reset.action')}
        description={t('settings.experimental.voicebox.reset.confirmBody')}
        confirmLabel={t('settings.experimental.voicebox.reset.action')}
        cancelLabel={t('settings.experimental.voicebox.reset.cancel')}
        destructive
        onConfirm={async () => {
          setConfirming(false);
          await run(() => voiceboxApi.reset(status.model)).catch(() => undefined);
        }}
      />
    </SettingsPanel>
  );
}

export const SettingsVoiceboxPage: React.FC = () => {
  const { capabilities, provisional } = useInstanceAuthorization();
  if (provisional) return null;  // Wait for the settled capabilities; never decide on replayed ones.
  // A direct URL obeys the same capability rule as the Experimental section.
  if (!capabilities.is_instance_owner) return <Navigate to={SETTINGS_LANDING_PATH} replace />;
  return <VoiceboxOwnerPage />;
};

const VoiceboxOwnerPage: React.FC = () => {
  const { t } = useTranslation();
  const [status, setStatus] = useState<VoiceboxStatus | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [actionError, setActionError] = useState<ErrorKey | null>(null);
  const [busy, setBusy] = useState(true);
  const live = useRef(true);

  // Every setState happens in the request's callbacks, never synchronously in the mount effect.
  const apply = useCallback((request: Promise<VoiceboxStatus>) => request.then(
    (next) => { if (live.current) { setStatus(next); setLoadFailed(false); } },
    () => { if (live.current) setLoadFailed(true); },
  ).finally(() => { if (live.current) setBusy(false); }), []);

  const model = status?.model;
  const load = useCallback((next?: string) => {
    setBusy(true);
    return apply(voiceboxApi.get(next ?? model));
  }, [apply, model]);

  useEffect(() => {
    live.current = true;
    void apply(voiceboxApi.get());  // busy starts true: the first load needs no synchronous update.
    return () => { live.current = false; };
  }, [apply]);

  // Every mutation is an explicit press; its answer is the new status. Code errors are rethrown
  // to the code box, which owns them; everything else lands in the page-level slot and a refresh.
  const run = useCallback(async (action: () => Promise<VoiceboxStatus>) => {
    setBusy(true);
    setActionError(null);
    try {
      const next = await action();
      if (live.current) setStatus(next);
      return true;
    } catch (error) {
      const code = error instanceof VoiceboxApiError ? error.code : '';
      if (code === 'wrong_or_expired' || code === 'too_many_attempts') throw error;
      if (live.current) setActionError(errorKey(error));
      // No second press before it is read: a late answer would cover the newer one.
      if (live.current && RELOAD_CODES.has(code)) await load();
      return false;
    } finally {
      if (live.current) setBusy(false);
    }
  }, [load]);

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
        title={t('settings.experimental.voicebox.title')}
        subtitle={t('settings.experimental.voicebox.subtitle')}
      >
        {loadFailed && !status && <p role="alert" className="text-[12px] text-destructive">{t('settings.experimental.voicebox.errors.loadFailed')}</p>}
        {status && status.models.length > 0 && (
          <ModelPicker status={status} busy={busy} onChange={(next) => { void load(next); }} />
        )}
        {/* Where recordings go, in every state: the privacy page refers to it. */}
        <p className="text-xs leading-relaxed text-muted">{t('settings.experimental.voicebox.recordingNote')}</p>
        {status && !status.enabled && <SwitchPanel busy={busy} run={run} />}
        {status?.enabled && status.plugin.state === 'unsupported' && <UnsupportedPanel />}
        {status?.enabled && !status.installed && status.plugin.state === 'missing' && (
          <InstallPanel key={status.model} status={status} onInstalled={() => { void load(); }} />
        )}
        {status?.enabled && !status.installed && status.plugin.state === 'installed' && (
          <p role="alert" className="text-[12px] text-destructive">{t('settings.experimental.voicebox.errors.pluginUnsupported')}</p>
        )}
        {status?.installed && status.state_unavailable && <ResetPanel status={status} busy={busy} run={run} />}
        {status?.installed && !status.state_unavailable && !status.binding && <PairPanel status={status} busy={busy} run={run} />}
        {status?.installed && !status.state_unavailable && status.binding && (
          <DevicePanel status={{ ...status, binding: status.binding }} busy={busy} run={run} />
        )}
        {actionError && <p role="alert" className="text-[12px] text-destructive">{t(actionError)}</p>}
      </SettingsPageShell>
    </div>
  );
};
