import type { ReactNode } from 'react';
import { Lock, MicOff, PenLine, Send, X } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { LOCKED_WARN_SECONDS, type HoldOver, type VoiceArcGeo, type VoiceArcTarget } from './voiceArc';
import type { HoldInterruptReason, HoldPhase } from './useHoldToTalk';

const clock = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;

/** Three concentric frosted-glass backdrop rings (outer gentle -> mid -> inner rich)
 *  starting under the 34px disc rim so the frosted glass continues seamlessly outward
 *  and fades with zero gap. */
function VoiceTargetHalo() {
  return (
    <>
      <span className="voice-target-halo-outer" aria-hidden="true" />
      <span className="voice-target-halo-mid" aria-hidden="true" />
      <span className="voice-target-halo" aria-hidden="true" />
    </>
  );
}

/** The arc overlay shared by Composer, Phone Tab Bar main Bot, and Bot Strip avatars:
 *  - Shield (blocks background taps while locked, interrupted, settling, or editing)
 *  - Viewport edge glow while locked (mint; gold in last 30s) or interrupted (gold)
 *  - Preview card positioned cleanly above the arc
 *  - Dashed arc connecting Lock (up-left), Cancel (straight up), Edit (up-right)
 *  - Three 68 px discs: slide targets while holding; once locked, Lock becomes Send (with pulsing ring), Cancel and Edit become tap buttons
 *  - One hint line pill between the arc and the thumb/box */
export function VoiceArcOverlay({
  geo,
  phase,
  over,
  pointer,
  seconds,
  heard,
  interruptReason,
  starting = false,
  awaitingLive = false,
  card,
  extraAboveArc,
  onSend,
  onCancel,
  onEdit,
  dialogLabel,
  className,
}: {
  geo: VoiceArcGeo;
  phase: Exclude<HoldPhase, 'idle' | 'pressing' | 'editing'>;
  over: HoldOver;
  pointer: 'touch' | 'mouse';
  seconds: number;
  /** Whether any words were heard (disables Edit tap button when interrupted with empty transcript). */
  heard: boolean;
  /** Why an interrupted take ended, so the hint pill matches the card copy. */
  interruptReason?: HoldInterruptReason | null;
  /** True while the card is showing the starting-microphone copy (`voiceHold` 4+, past 300 ms). */
  starting?: boolean;
  /** True while waiting for `live` on `voiceHold` 4+ (hides the locked send hint until `live`). */
  awaitingLive?: boolean;
  /** The VoiceCard element rendered above the arc. */
  card: ReactNode;
  /** Optional pill above the arc (e.g. staged composer attachments). */
  extraAboveArc?: ReactNode;
  onSend?: () => void;
  onCancel?: () => void;
  onEdit?: () => void;
  dialogLabel?: string;
  className?: string;
}) {
  const { t } = useTranslation();
  const holding = phase === 'starting' || phase === 'listening' || phase === 'recording' || phase === 'armed';
  const locked = phase === 'locked';
  const interrupted = phase === 'interrupted';
  const nearCap = locked && seconds >= LOCKED_WARN_SECONDS;
  const targetsVisible = holding || locked || interrupted;
  const shieldVisible = locked || interrupted || phase === 'settling';

  const micStarting = phase === 'starting' || ((locked || phase === 'armed') && starting);

  const hintText = (() => {
    if (locked) {
      if (starting || awaitingLive) return null;
      return nearCap ? t('voice.hintLockedNearCap') : t('voice.hintLocked');
    }
    if (interrupted) {
      if (interruptReason === 'cap') return heard ? t('voice.hintCap') : t('voice.hintCapEmpty');
      if (interruptReason === 'send-failed') return t('voice.hintSendFailed');
      if (interruptReason === 'failed' && !heard) return t('voice.hintFailed');
      return heard ? t('voice.hintInterrupted') : t('voice.hintInterruptedEmpty');
    }
    if (over === 'cancel' || over === 'away') return t('voice.hintCancel');
    if (over === 'edit') return t('voice.hintEdit');
    if (over === 'lock') return t('voice.hintLock');
    if (micStarting) return t('voice.hintCancel');
    return pointer === 'mouse' ? t('voice.hintHomeMouse') : t('voice.hintHome');
  })();

  const hintTone = (() => {
    if (holding) {
      if (over === 'cancel' || over === 'away') return 'border-destructive/50 text-destructive-ink';
      if (over === 'lock') return 'border-cyan/50 text-cyan-ink';
      if (over === 'edit') return 'border-border-strong text-foreground';
      if (micStarting) return 'border-border-strong text-muted';
      return 'border-border-strong text-mint-ink';
    }
    if (locked) return nearCap ? 'border-gold/50 text-gold-ink' : 'border-border-strong text-mint-ink';
    return 'border-border-strong text-foreground';
  })();

  const targets: { key: VoiceArcTarget; icon: ReactNode; label: string }[] = [
    { key: 'lock', icon: <Lock className="size-5.5 transition-colors" />, label: t('voice.lock') },
    { key: 'cancel', icon: <X className="size-6 transition-colors" />, label: t('voice.cancel') },
    { key: 'edit', icon: <PenLine className="size-5.5 transition-colors" />, label: t('voice.edit') },
  ];

  const isTapMode = locked || interrupted;

  return (
    <>
      {shieldVisible && <div className={clsx('fixed inset-0 z-40 touch-none', className)} aria-hidden="true" />}
      {(locked || interrupted) && (
        <div
          className={clsx(
            'pointer-events-none fixed inset-0 z-40',
            interrupted ? 'voice-edge-cut' : nearCap ? 'voice-edge-warn' : 'voice-edge-live',
            className,
          )}
          aria-hidden="true"
        />
      )}
      <div
        className={clsx('pointer-events-none fixed inset-0 z-50', className)}
        role="dialog"
        aria-label={dialogLabel}
      >
        <div
          className="pointer-events-none absolute z-10 flex flex-col items-center gap-3"
          style={{ bottom: geo.cardB, left: geo.cardL, width: geo.cardW }}
        >
          <div className="pointer-events-auto w-full">{card}</div>
          {extraAboveArc}
        </div>

        {targetsVisible && (
          <>
            <svg
              className="pointer-events-none absolute left-0 top-0"
              width={geo.W}
              height={geo.H}
              viewBox={`0 0 ${geo.W} ${geo.H}`}
              aria-hidden="true"
            >
              <path
                d={`M ${geo.t.lock.x} ${geo.H - geo.t.lock.b} A ${geo.R} ${geo.R} 0 0 1 ${geo.t.edit.x} ${geo.H - geo.t.edit.b}`}
                fill="none"
                stroke="color-mix(in srgb, var(--foreground) 34%, transparent)"
                strokeWidth={2.5}
                strokeDasharray="2 8"
                strokeLinecap="round"
              />
            </svg>

            {hintText && (
              <div
                data-voice-hint
                className="pointer-events-none absolute z-10 -translate-x-1/2 translate-y-1/2"
                style={{ left: geo.hint.x, bottom: geo.hint.b }}
              >
                <div
                  className={clsx(
                    'relative inline-flex h-7 items-center gap-1.5 whitespace-nowrap rounded-full border bg-popover px-3 text-xs font-bold shadow-sm transition-colors',
                    hintTone,
                  )}
                >
                  {hintText}
                </div>
              </div>
            )}

            {targets.map(({ key, icon, label }) => {
              const point = geo.t[key];
              if (key === 'lock' && locked) {
                return (
                  <button
                    key={key}
                    type="button"
                    data-voice-target="send"
                    data-voice-warn={nearCap ? 'true' : undefined}
                    aria-label={t('voice.send')}
                    onClick={onSend}
                    className="pointer-events-auto absolute -mb-[34px] -ml-[34px] size-[68px] cursor-pointer rounded-full touch-manipulation active:scale-92 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    style={{ left: point.x, bottom: point.b }}
                  >
                    <VoiceTargetHalo />
                    <span
                      className={clsx(
                        'voice-target-disc voice-target-snap relative flex size-full flex-col items-center justify-center gap-0.5 rounded-full text-[11px] font-bold leading-none transition-[transform,background-color,border-color,color,box-shadow] duration-150',
                        nearCap
                          ? 'voice-target-disc-warn text-gold-ink'
                          : 'voice-target-disc-send text-mint-ink',
                      )}
                    >
                      <span
                        className={clsx(
                          'voice-ring-ping pointer-events-none absolute -inset-0.5 rounded-full border-2',
                          nearCap ? 'border-gold' : 'border-mint',
                        )}
                        aria-hidden="true"
                      />
                      <Send className="size-5.5 -translate-x-px translate-y-px" />
                      <span>{t('voice.send')}</span>
                    </span>
                  </button>
                );
              }

              if (key === 'lock' && interrupted) {
                return (
                  <div
                    key={key}
                    data-voice-target="rec"
                    className="pointer-events-none absolute -mb-[34px] -ml-[34px] size-[68px]"
                    style={{ left: point.x, bottom: point.b }}
                    role="status"
                    aria-label={t('voice.cutOff')}
                  >
                    <VoiceTargetHalo />
                    <div className="voice-target-disc voice-target-disc-warn voice-target-snap relative flex size-full flex-col items-center justify-center gap-0.5 rounded-full text-gold-ink leading-none font-bold">
                      <MicOff className="size-5" />
                      <span className="font-mono text-xs font-bold tabular-nums">{clock(seconds)}</span>
                    </div>
                  </div>
                );
              }

              const active = holding && over === key;
              const dimmed = holding && over !== 'home' && over !== key;
              // Only interrupted takes (capture already stopped) disable Edit when empty; a locked
              // take without live preview can still tap Edit to stop capture and transcribe.
              const editDisabled = interrupted && key === 'edit' && !heard;

              const faceClass = clsx(
                'voice-target-disc relative flex size-full flex-col items-center justify-center gap-0.5 rounded-full text-[11px] font-bold leading-none transition-[transform,scale,background-color,border-color,color,box-shadow] duration-150',
                isTapMode && 'voice-target-snap',
                active
                  ? key === 'cancel'
                    ? 'voice-target-disc-active-cancel scale-[1.18] text-destructive-ink'
                    : key === 'edit'
                      ? 'voice-target-disc-active-edit scale-[1.18] text-foreground'
                      : 'voice-target-disc-active-lock scale-[1.18] text-cyan-ink'
                  : key === 'cancel'
                    ? 'voice-target-disc-cancel text-foreground'
                    : key === 'lock'
                      ? 'voice-target-disc-lock text-foreground'
                      : 'text-foreground',
                // Never put `opacity < 1` on the `.voice-target-disc` glass shell itself:
                // doing so creates a WebKit Backdrop Root and makes untargeted discs read
                // as "more glass" than resting ones. Instead keep the glass shell intact and
                // gently step back scale + foreground ink when another target is armed.
                dimmed && 'scale-[0.94]',
                editDisabled && 'opacity-40',
              );

              const iconTone = active
                ? 'text-current'
                : key === 'cancel'
                  ? 'text-destructive-ink'
                  : key === 'lock'
                    ? 'text-cyan-ink'
                    : 'text-foreground';

              if (isTapMode) {
                return (
                  <button
                    key={key}
                    type="button"
                    data-voice-target={key}
                    disabled={editDisabled}
                    aria-label={label}
                    onClick={key === 'cancel' ? onCancel : onEdit}
                    className="pointer-events-auto absolute -mb-[34px] -ml-[34px] size-[68px] cursor-pointer touch-manipulation active:scale-92 disabled:cursor-not-allowed"
                    style={{ left: point.x, bottom: point.b }}
                  >
                    <VoiceTargetHalo />
                    <span className={faceClass}>
                      <span className={iconTone}>{icon}</span>
                      <span>{label}</span>
                    </span>
                  </button>
                );
              }

              return (
                <div
                  key={key}
                  data-voice-target={key}
                  data-voice-active={active ? 'true' : undefined}
                  className="pointer-events-none absolute -mb-[34px] -ml-[34px] size-[68px]"
                  style={{ left: point.x, bottom: point.b }}
                >
                  <VoiceTargetHalo />
                  <div className={faceClass}>
                    <span className={iconTone}>{icon}</span>
                    <span>{label}</span>
                  </div>
                </div>
              );
            })}
          </>
        )}
      </div>
    </>
  );
}
