import { useState } from 'react';
import { Keyboard, RotateCcw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import {
  ACTION_SHORTCUT_IDS,
  actionShortcutsEqual,
  defaultActionShortcuts,
  isAltGraphShortcutEvent,
  isReservedActionShortcut,
  isPlainEscape,
  readActionShortcuts,
  shortcutFromKeyboardEvent,
  useActionShortcutLabel,
  useActionShortcuts,
  writeActionShortcuts,
  type ActionShortcutId,
} from '@/lib/actionShortcuts';
import { isApplePlatform } from '@/lib/platform';
import {
  desktopPetShortcutFromKeyboardEvent,
  desktopPetShortcutMatchesAction,
  desktopPetShortcutsEqual,
  formatDesktopPetShortcut,
  desktopPetOwnsBotShortcut,
} from '@/lib/desktopPetShortcuts';
import type { DesktopPetSettings } from '@/lib/desktopShell';
import { isDesktopShell, isDesktopShellReconnectingError } from '@/lib/desktopShell';
import { botIndexFromShortcut, botShortcutLabel } from '@/lib/botShortcuts';
import { archiveSessionShortcutLabel } from '../workbench/chatShortcuts';
import { useDesktopPetSettings } from '@/lib/useDesktopPetSettings';
import { Button } from '@/components/ui/button';
import { Select } from '@/components/ui/select';
import type { TranslationKey } from '@/i18n/types';
import { SettingsPageShell } from './SettingsPageShell';
import { SettingsPanel, SettingsRow } from './SettingsPrimitives';

const SHORTCUT_IDS: readonly ActionShortcutId[] = ACTION_SHORTCUT_IDS;
const ACTION_SHORTCUT_TITLE_KEYS: Record<ActionShortcutId, TranslationKey> = {
  voiceInput: 'settings.shortcuts.voiceInput.title',
  switchModel: 'settings.shortcuts.switchModel.title',
  showPageAnnotation: 'settings.shortcuts.showPageAnnotation.title',
};
type DesktopShortcutId = 'desktopVoice' | 'desktopToggle';
type CaptureId = ActionShortcutId | DesktopShortcutId;

export const SettingsShortcutsPage: React.FC = () => {
  const { t } = useTranslation();
  const shortcuts = useActionShortcuts();
  const pet = useDesktopPetSettings();
  const occupiedBotShortcuts = Array.from({ length: 9 }, (_, index) => index)
    .filter((index) => desktopPetOwnsBotShortcut(index, pet.state));
  const [capturing, setCapturing] = useState<CaptureId | null>(null);
  const [error, setError] = useState<{ id: CaptureId; message: string } | null>(null);
  const [persistError, setPersistError] = useState<string | null>(null);
  const shortcutLabels: Record<ActionShortcutId, string> = {
    voiceInput: useActionShortcutLabel(shortcuts.voiceInput),
    switchModel: useActionShortcutLabel(shortcuts.switchModel),
    showPageAnnotation: useActionShortcutLabel(shortcuts.showPageAnnotation),
  };

  const actionLabel = (id: ActionShortcutId): string => t(ACTION_SHORTCUT_TITLE_KEYS[id]);
  const desktopActionLabel = (id: DesktopShortcutId): string => t(
    id === 'desktopVoice' ? 'settings.shortcuts.desktopMiniVoice.title' : 'settings.shortcuts.desktopMiniToggle.title',
  );

  const capture = (id: CaptureId, event: React.KeyboardEvent<HTMLButtonElement>) => {
    if (capturing !== id) return;
    event.preventDefault();
    event.stopPropagation();
    if (isPlainEscape(event)) {
      setCapturing(null);
      setError(null);
      return;
    }
    if (isAltGraphShortcutEvent(event.nativeEvent)) {
      setError({ id, message: t('settings.shortcuts.reserved') });
      return;
    }
    if (isDesktopShell() && botIndexFromShortcut(event.nativeEvent) !== null) {
      setError({ id, message: t('settings.shortcuts.reserved') });
      return;
    }

    if (id === 'desktopVoice' || id === 'desktopToggle') {
      if (!pet.state || !pet.actions) return;
      const next = desktopPetShortcutFromKeyboardEvent(event.nativeEvent);
      if (!next) {
        setError({ id, message: t('settings.shortcuts.modifierRequired') });
        return;
      }
      const other = id === 'desktopVoice' ? pet.state.toggle_shortcut : pet.state.voice_shortcut;
      if (desktopPetShortcutsEqual(next, other)) {
        setError({
          id,
          message: t('settings.shortcuts.conflict', { action: desktopActionLabel(id === 'desktopVoice' ? 'desktopToggle' : 'desktopVoice') }),
        });
        return;
      }
      const actionShortcuts = readActionShortcuts();
      const actionConflict = SHORTCUT_IDS.find(
        (candidate) => desktopPetShortcutMatchesAction(next, actionShortcuts[candidate]),
      );
      if (actionConflict) {
        setError({ id, message: t('settings.shortcuts.conflict', { action: actionLabel(actionConflict) }) });
        return;
      }
      const target = id === 'desktopVoice' ? 'voice' : 'toggle';
      setCapturing(null);
      setError(null);
      void pet.apply(() => pet.actions!.setShortcut(target, next));
      return;
    }

    const next = shortcutFromKeyboardEvent(event.nativeEvent);
    if (!next) {
      setError({ id, message: t('settings.shortcuts.modifierRequired') });
      return;
    }
    if (isReservedActionShortcut(id, next)) {
      setError({ id, message: t('settings.shortcuts.reserved') });
      return;
    }
    const storedShortcuts = readActionShortcuts();
    const conflict = SHORTCUT_IDS.find(
      (candidate) => candidate !== id && actionShortcutsEqual(storedShortcuts[candidate], next),
    );
    if (conflict) {
      setError({
        id,
        message: t('settings.shortcuts.conflict', { action: actionLabel(conflict) }),
      });
      return;
    }
    if (
      pet.state
      && (
        desktopPetShortcutMatchesAction(pet.state.voice_shortcut, next)
        || desktopPetShortcutMatchesAction(pet.state.toggle_shortcut, next)
      )
    ) {
      const conflict = desktopPetShortcutMatchesAction(pet.state.voice_shortcut, next)
        ? 'desktopVoice'
        : 'desktopToggle';
      setError({ id, message: t('settings.shortcuts.conflict', { action: desktopActionLabel(conflict) }) });
      return;
    }

    if (!writeActionShortcuts({ ...storedShortcuts, [id]: next })) {
      setPersistError(t('settings.shortcuts.saveFailed'));
      return;
    }
    setPersistError(null);
    setCapturing(null);
    setError(null);
  };

  const shortcutControl = (id: ActionShortcutId) => {
    const active = capturing === id;
    const message = error?.id === id ? error.message : null;
    return (
      <div className="flex min-w-[190px] flex-col items-stretch gap-1.5 md:items-end">
        <button
          type="button"
          data-shortcut-capture={active ? 'active' : undefined}
          aria-label={t('settings.shortcuts.change', { action: actionLabel(id) })}
          aria-pressed={active}
          onClick={() => {
            setCapturing(active ? null : id);
            setError(null);
            setPersistError(null);
          }}
          onBlur={() => {
            setCapturing((current) => (current === id ? null : current));
          }}
          onKeyDown={(event) => capture(id, event)}
          className={clsx(
            'flex h-9 w-full items-center justify-between gap-3 rounded-lg border bg-surface-2 px-3 text-left transition-colors md:w-[190px]',
            'focus:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            active
              ? 'border-mint/60 text-mint-ink'
              : 'border-edge text-foreground hover:border-mint/35 bg-field hover:bg-field-hover',
          )}
        >
          <Keyboard className="size-3.5 shrink-0 text-muted" />
          <kbd className="min-w-0 flex-1 truncate text-right font-mono text-[12px] font-semibold">
            {active ? t('settings.shortcuts.pressKeys') : shortcutLabels[id]}
          </kbd>
        </button>
        <span
          role={message ? 'alert' : undefined}
          className={clsx('min-h-4 text-[10px] leading-4', message ? 'text-destructive-ink' : 'text-muted')}
        >
          {message ?? (active ? t('settings.shortcuts.escapeToCancel') : '')}
        </span>
      </div>
    );
  };

  const desktopShortcutControl = (id: DesktopShortcutId, petState: DesktopPetSettings) => {
    const active = capturing === id;
    const message = error?.id === id ? error.message : null;
    const shortcut = id === 'desktopVoice' ? petState.voice_shortcut : petState.toggle_shortcut;
    const nativeError = petState.errors.find(
      (error) => error.target === (id === 'desktopVoice' ? 'voice' : 'toggle'),
    );
    const label = formatDesktopPetShortcut(shortcut, t, isApplePlatform());
    return (
      <div className="flex min-w-[190px] flex-col items-stretch gap-1.5 md:items-end">
        <button
          type="button"
          data-shortcut-capture={active ? 'active' : undefined}
          aria-label={t('settings.shortcuts.change', { action: desktopActionLabel(id) })}
          aria-pressed={active}
          disabled={pet.loading}
          onClick={() => {
            setCapturing(active ? null : id);
            setError(null);
            setPersistError(null);
          }}
          onBlur={() => setCapturing((current) => (current === id ? null : current))}
          onKeyDown={(event) => capture(id, event)}
          className={clsx(
            'flex h-9 w-full items-center justify-between gap-3 rounded-lg border bg-surface-2 px-3 text-left transition-colors md:w-[190px]',
            'focus:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            active
              ? 'border-mint/60 text-mint-ink'
              : 'border-edge text-foreground hover:border-mint/35 bg-field hover:bg-field-hover',
          )}
        >
          <Keyboard className="size-3.5 shrink-0 text-muted" />
          <kbd className="min-w-0 flex-1 truncate text-right font-mono text-[12px] font-semibold">
            {active ? t('settings.shortcuts.pressKeys') : label}
          </kbd>
        </button>
        <span
          role={message || nativeError ? 'alert' : undefined}
          className={clsx('min-h-4 text-[10px] leading-4', message || nativeError ? 'text-destructive-ink' : 'text-muted')}
        >
          {message
            ?? (nativeError
              ? t('settings.shortcuts.registrationFailed', { shortcut: formatDesktopPetShortcut(nativeError.shortcut, t, isApplePlatform()) })
              : active ? t('settings.shortcuts.escapeToCancel') : '')}
        </span>
      </div>
    );
  };

  const reset = () => {
    setCapturing(null);
    setError(null);
    if (!pet.supported || !pet.actions) {
      if (!writeActionShortcuts(defaultActionShortcuts())) {
        setPersistError(t('settings.shortcuts.saveFailed'));
        return;
      }
      setPersistError(null);
      return;
    }
    void pet.apply(async () => {
      const state = await pet.actions!.resetShortcuts();
      if (state.errors.length) return state;
      if (!writeActionShortcuts(defaultActionShortcuts())) {
        setPersistError(t('settings.shortcuts.saveFailed'));
        return state;
      }
      setPersistError(null);
      // Native defaults were accepted as a pair before resetting browser actions.
      return state;
    });
  };

  return (
    <SettingsPageShell
      activeTab="shortcuts"
      title={t('settings.shortcuts.title')}
      subtitle={t('settings.shortcuts.subtitle')}
      actions={
        <Button
          type="button"
          variant="secondary"
          size="xs"
          onClick={reset}
          disabled={pet.loading || (pet.supported && !pet.state)}
        >
          <RotateCcw className="size-3.5" />
          {t('settings.shortcuts.reset')}
        </Button>
      }
    >
      {pet.supported && pet.error && (
        <p role="alert" className={isDesktopShellReconnectingError(pet.error) ? 'text-xs text-muted' : 'text-xs text-destructive-ink'}>
          {t(isDesktopShellReconnectingError(pet.error) ? 'common.desktopShellReconnecting' : 'settings.shortcuts.desktopSaveFailed')}
        </p>
      )}
      {persistError && (
        <p role="alert" className="text-xs text-destructive-ink">
          {persistError}
        </p>
      )}
      {/* ui/design: settings/shortcuts/desktop-built-in */}
      {isDesktopShell() && (
        <SettingsPanel
          title={t('settings.shortcuts.builtIn.title')}
          description={t('settings.shortcuts.builtIn.description')}
        >
          <SettingsRow
            title={t('settings.shortcuts.builtIn.switchBot')}
            description={(
              <>
                <span>{t('settings.shortcuts.builtIn.switchBotDescription')}</span>
                {occupiedBotShortcuts.map((index) => (
                  <span key={index} className="mt-1 block text-foreground">
                    {t('settings.shortcuts.builtIn.usedByMini', { shortcut: botShortcutLabel(index) })}
                  </span>
                ))}
              </>
            )}
            control={<kbd className="text-xs font-semibold text-foreground">{t(isApplePlatform() ? 'settings.shortcuts.builtIn.botMac' : 'settings.shortcuts.builtIn.botWindows')}</kbd>}
          />
          <SettingsRow
            title={t('settings.shortcuts.builtIn.switchDock')}
            control={<kbd className="text-xs font-semibold text-foreground">{t(isApplePlatform() ? 'settings.shortcuts.builtIn.dockMac' : 'settings.shortcuts.builtIn.dockWindows')}</kbd>}
          />
          <SettingsRow
            title={t('settings.shortcuts.builtIn.archiveConversation')}
            control={<kbd className="text-xs font-semibold text-foreground">{archiveSessionShortcutLabel()}</kbd>}
          />
        </SettingsPanel>
      )}
      <SettingsPanel
        title={
          <span className="inline-flex items-center gap-2">
            <Keyboard className="size-3.5 text-mint-ink" />
            {t('settings.shortcuts.panelTitle')}
          </span>
        }
        description={t('settings.shortcuts.panelDescription')}
      >
        <SettingsRow
          title={actionLabel('voiceInput')}
          description={t('settings.shortcuts.voiceInput.description')}
          control={shortcutControl('voiceInput')}
        />
        <SettingsRow
          title={actionLabel('switchModel')}
          description={t('settings.shortcuts.switchModel.description')}
          control={shortcutControl('switchModel')}
        />
        <SettingsRow
          title={actionLabel('showPageAnnotation')}
          description={t('settings.shortcuts.showPageAnnotation.description')}
          control={shortcutControl('showPageAnnotation')}
        />
      </SettingsPanel>
      {pet.supported && pet.state && (
        <SettingsPanel
          title={
            <span className="inline-flex items-center gap-2">
              <Keyboard className="size-3.5 text-mint-ink" />
              {t('settings.shortcuts.desktopMiniTitle')}
            </span>
          }
          description={t('settings.shortcuts.desktopMiniDescription')}
        >
          <SettingsRow
            title={desktopActionLabel('desktopVoice')}
            description={t('settings.shortcuts.desktopMiniVoice.description')}
            control={desktopShortcutControl('desktopVoice', pet.state)}
          />
          <SettingsRow
            title={desktopActionLabel('desktopToggle')}
            description={t('settings.shortcuts.desktopMiniToggle.description')}
            control={desktopShortcutControl('desktopToggle', pet.state)}
          />
          <SettingsRow
            title={t('settings.shortcuts.desktopMiniMode.title')}
            description={t('settings.shortcuts.desktopMiniMode.description')}
            control={(
              <Select
                aria-label={t('settings.shortcuts.desktopMiniMode.title')}
                value={pet.state.voice_mode}
                disabled={pet.loading}
                onChange={(event) => {
                  if (!pet.actions) return;
                  void pet.apply(() => pet.actions!.setVoiceMode(event.target.value as 'hold' | 'toggle'));
                }}
                wrapperClassName="w-[190px] max-w-full"
                className="h-9 rounded-lg px-3 text-[12px]"
              >
                <option value="hold">{t('settings.shortcuts.desktopMiniMode.hold')}</option>
                <option value="toggle">{t('settings.shortcuts.desktopMiniMode.toggle')}</option>
              </Select>
            )}
          />
        </SettingsPanel>
      )}
    </SettingsPageShell>
  );
};
