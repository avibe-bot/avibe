// Settings › Experimental › Letters between Bots (ui/design: mail/own-state/*,
// kit/mail-own-state.tsx @ 4099ee9512, contract-own-state.md draft 5).
import React from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, Mail } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { pressBeganElsewhere } from '@/lib/pointerPressGuard';
import { ToggleSwitch } from '../SettingsPrimitives';
import type { MailOwnStateLine } from './mailOwnStateApi';
import {
  isNewKeyLine,
  type MailExperimentFeedback,
  type MailOwnStateController,
} from './useMailOwnState';

function lineTextKey(line: MailOwnStateLine, allowRunning: boolean) {
  switch (line) {
    case 'pair':
      return 'settings.experimental.mail.line.pair';
    case 'pair_again':
      return 'settings.experimental.mail.line.pairAgain';
    case 'not_offered':
      return 'settings.experimental.mail.line.notOffered';
    case 'allow':
      return allowRunning
        ? 'settings.experimental.mail.line.allowAsked'
        : 'settings.experimental.mail.line.allow';
    case 'unreadable':
      return 'settings.experimental.mail.line.unreadable';
    case 'key_gone':
      return 'settings.experimental.mail.line.keyGone';
    case 'letters_left':
      return 'settings.experimental.mail.line.lettersLeft';
  }
}

export const MailExperimentRow: React.FC<{ controller: MailOwnStateController }> = ({ controller }) => {
  const { t } = useTranslation();
  const {
    visible,
    state,
    toggling,
    atTheMac,
    allowRunning,
    allowBusy,
    newKeyBusy,
    activeConfirm,
    confirmDialogLine,
    onToggle,
    onPair,
    onPairAgain,
    onAllow,
    onOpenNewKeyConfirm,
    onCloseConfirm,
    onConfirmNewKey,
  } = controller;

  if (!visible) return null;

  const activeLine = state?.enabled === true ? state.line : null;
  // Key the action block on line + seen so if the cause or `seen` changes while a pointer
  // or keyboard press is held down, the old button unmounts and cannot activate the next state.
  const actionBlockKey = activeLine ? `${activeLine}:${state?.seen ?? ''}` : '';
  const switchGuard = state !== null ? `mail-own:switch:${state.enabled ? 'on' : 'off'}` : '';
  const allowGuard = 'mail-own:allow';
  const newKeyGuard = activeLine ? `mail-own:new-key:${activeLine}:${state?.seen ?? ''}` : '';
  const confirmGuard = activeConfirm ? `mail-own:confirm:${activeConfirm.line}:${activeConfirm.seen}` : undefined;

  let actionButton: React.ReactNode = null;
  if (activeLine === 'pair') {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        className="shrink-0 self-start md:self-center"
        onClick={onPair}
      >
        {t('settings.experimental.mail.action.pair')}
      </Button>
    );
  } else if (activeLine === 'pair_again') {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        className="shrink-0 self-start md:self-center"
        onClick={onPairAgain}
      >
        {t('settings.experimental.mail.action.pairAgain')}
      </Button>
    );
  } else if (activeLine === 'allow') {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        data-press-guard={allowGuard}
        className="shrink-0 self-start md:self-center"
        disabled={allowBusy}
        aria-busy={allowBusy}
        onClick={(event) => {
          if (pressBeganElsewhere(event, allowGuard)) return;
          onAllow();
        }}
      >
        {allowBusy ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
        {atTheMac
          ? t('settings.experimental.mail.action.allow')
          : t('settings.experimental.mail.action.allowOnMac')}
      </Button>
    );
  } else if (isNewKeyLine(activeLine)) {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        data-press-guard={newKeyGuard}
        className="shrink-0 self-start md:self-center"
        disabled={newKeyBusy || !state?.seen}
        aria-busy={newKeyBusy}
        onClick={(event) => {
          if (pressBeganElsewhere(event, newKeyGuard)) return;
          onOpenNewKeyConfirm();
        }}
      >
        {newKeyBusy ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
        {t('settings.experimental.mail.action.newKey')}
      </Button>
    );
  }

  return (
    <div data-experiment="mail" className="flex flex-col gap-2.5 border-t border-border px-4 py-3.5 md:px-5">
      <div className="flex min-h-9 items-center gap-3">
        <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
          <Mail aria-hidden="true" className="size-4 text-mint-ink" />
        </span>
        <span className="flex min-w-0 flex-1 flex-col gap-1">
          <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.mail.title')}</span>
          <span className="text-[12px] leading-relaxed text-muted">{t('settings.experimental.mail.description')}</span>
        </span>
        {/* While the state is unknown (initial load failed), omit the switch rather than drawing it "off". */}
        {state !== null ? (
          <span
            data-press-guard={switchGuard}
            className="inline-flex shrink-0"
            onClickCapture={(event) => {
              if (pressBeganElsewhere(event, switchGuard)) {
                event.preventDefault();
                event.stopPropagation();
              }
            }}
          >
            <ToggleSwitch
              enabled={state.enabled}
              disabled={toggling}
              onClick={onToggle}
              label={t('settings.experimental.mail.title')}
            />
          </span>
        ) : null}
      </div>
      {activeLine ? (
        <div
          key={actionBlockKey}
          data-mail-block={activeLine}
          className="flex flex-col gap-2 pl-12 md:flex-row md:items-center md:gap-4"
        >
          <span className="min-w-0 flex-1 text-xs leading-relaxed text-foreground">
            {t(lineTextKey(activeLine, allowRunning))}
          </span>
          {actionButton}
        </div>
      ) : null}
      <ConfirmDialog
        open={activeConfirm !== null}
        onOpenChange={(open) => {
          if (!open) onCloseConfirm();
        }}
        confirmPressGuard={confirmGuard}
        onConfirm={onConfirmNewKey}
        destructive
        title={t('settings.experimental.mail.confirmNewKey.title')}
        description={
          (activeConfirm?.line ?? confirmDialogLine) === 'letters_left'
            ? t('settings.experimental.mail.confirmNewKey.descriptionLettersLeft')
            : t('settings.experimental.mail.confirmNewKey.descriptionKeyGone')
        }
        confirmLabel={t('settings.experimental.mail.confirmNewKey.confirm')}
        cancelLabel={t('settings.experimental.mail.confirmNewKey.cancel')}
      />
    </div>
  );
};

/** Renders row failures (including `unchanged`) under the Experimental list, matching restore-points. */
export const MailExperimentAlert: React.FC<{ feedback: MailExperimentFeedback | null }> = ({ feedback }) => {
  if (!feedback) return null;
  return (
    <div role="alert" data-mail-feedback={feedback.kind} className="flex flex-col gap-0.5 text-xs text-destructive">
      <p>{feedback.text}</p>
      {feedback.detail ? <p className="break-words font-mono text-[11px] text-muted">{feedback.detail}</p> : null}
    </div>
  );
};
