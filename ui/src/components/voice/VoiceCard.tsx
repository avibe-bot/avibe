import { useEffect, useLayoutEffect, useRef, type ReactNode } from 'react';
import { AlertTriangle, ChevronUp, CloudOff, Loader2, MessagesSquare, MicOff, RotateCcw, Send, X } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import type { VoiceLevelSource } from '@/lib/voiceLevel';
import type { VoiceCaptureState } from '@/lib/voiceRecording';
import { BotAvatar } from '../ui/bot-avatar';
import { Button } from '../ui/button';
import { LOCKED_WARN_SECONDS, type HoldInterruptReason } from './useHoldToTalk';
import { VoiceMeter } from './VoiceMeter';
import { VoiceClose, VoiceHalo, type VoiceTarget } from './VoicePrimitives';

export { VoiceClose, VoiceHalo, type VoiceTarget };

// The parts every hold-to-talk shares (ui/design: mobile/main-bot-voice/d-recording,
// composer/hold-mobile/d-recording): the card the take is heard in, and the target the
// finger slides to to cancel. The tab bar's main Bot anchors them above the bar; a
// composer anchors them above itself.

export type VoiceCardPhase = 'starting' | 'listening' | 'recording' | 'armed' | 'locked' | 'settling' | 'interrupted';

/** A microphone that gives the take no sound: its meter flat. */
const NO_SOUND_LEVEL: VoiceLevelSource = { read: () => 0, still: Array.from({ length: 24 }, () => 0) };

/** A take recorded without Web Audio has no level at all, so it shows no meter: a dot that breathes
 *  (opacity only; still with reduced motion) beside a still line, the clock above counting. */
function VoiceRecordingMark() {
  return (
    <div className="flex h-6 items-center gap-2" aria-hidden="true" data-voice-recording>
      <span className="size-2 rounded-full bg-mint motion-safe:animate-pulse" />
      <span className="h-px w-32 rounded-full bg-mint/30" />
    </div>
  );
}

const clock = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;

/** The take as it is heard: who it goes to, the clock, the live transcript (the settled part dark,
 *  the tail the recognizer may still revise light), and the meter (the microphone's real level;
 *  flat and red while a release would cancel; a sweep beside "Finishing…", with a gray × that stops
 *  waiting), or — once the take was cut off — why, and what can be done (`actions`, default Retry /
 *  Send). A long transcript
 *  scrolls inside the card and stays on its newest line while the take runs, with the top edge
 *  fading to say there is more above. */
export function VoiceCard({
  to,
  phase,
  text = '',
  stash = '',
  seconds,
  reason = 'dropped',
  long = false,
  actions,
  level,
  liveUnavailable = false,
  weakConnection = false,
  captureState = 'live',
  starting = false,
  onCancel,
  streamTidy = false,
}: {
  to: VoiceTarget;
  phase: VoiceCardPhase;
  text?: string;
  stash?: string;
  seconds: number;
  reason?: HoldInterruptReason;
  /** Fade the top edge whatever the measured height (a static frame of a long take). */
  long?: boolean;
  actions?: ReactNode;
  /** The microphone's loudness, for the meter (`useHoldToTalk().level`). */
  level?: VoiceLevelSource | null;
  /** Live recognition is not working for this take: the card says so, quietly, and that the
   *  take is still transcribed in full on release (`useHoldToTalk().liveUnavailable`). */
  liveUnavailable?: boolean;
  /** Sent speech went 3 s without any live preview echo (`useHoldToTalk().weakConnection`):
   *  replaces the empty listening prompt (or sits quietly below prior words) while recording goes on. */
  weakConnection?: boolean;
  /** Recorded without Web Audio (`recorder`: no level to draw, so the meter holds still), or so
   *  and getting no sound from the microphone (`no_sound`: the card says so; the take goes on). */
  captureState?: VoiceCaptureState;
  /** Locked while the microphone is still starting (`voiceHold` 4+, before `live`): keeps the
   *  starting words and level animation without changing the card's size or layout. */
  starting?: boolean;
  /** Settling: stop waiting for the take's words (`useHoldToTalk().cancelSettling`), the × at the
   *  end of the "Finishing…" line (ui/design: composer/hold-mobile/f-settling). */
  onCancel?: (() => void) | null;
  /** True while a long hold-to-send take is streaming tidied stretches in place over muted raw speech. */
  streamTidy?: boolean;
}) {
  const { t } = useTranslation();
  const scroller = useRef<HTMLDivElement | null>(null);
  const fade = useRef<HTMLDivElement | null>(null);
  const fadeBelow = useRef<HTMLDivElement | null>(null);
  // Where the tidied words end and the words as spoken go on.
  const seam = useRef<HTMLSpanElement | null>(null);
  const settling = phase === 'settling';
  const armed = phase === 'armed';
  const locked = phase === 'locked';
  const interrupted = phase === 'interrupted';
  const micStarting = phase === 'starting' || ((locked || armed) && starting);
  const running = phase === 'starting' || phase === 'listening' || phase === 'recording' || armed || locked;
  const nearCap = locked && seconds >= LOCKED_WARN_SECONDS;
  const showWeakConnection = running && !armed && !micStarting && captureState !== 'no_sound' && weakConnection;
  // Keep the newest words in view while they arrive (once the take is over the reader scrolls),
  // and fade the top edge only when there is more above. Skip layout reads while empty.
  useLayoutEffect(() => {
    const node = scroller.current;
    if (!node) return;
    if (!text && !stash && !long) {
      if (fade.current) fade.current.hidden = true;
      if (fadeBelow.current) fadeBelow.current.hidden = true;
      return;
    }
    if (running) node.scrollTop = node.scrollHeight;
    if (settling && streamTidy && seam.current) {
      // The tidied words arrive from the first line, which a long take has scrolled out of sight: the card
      // goes to where they end (on release, the first line) and keeps that place on its third line, with
      // whole lines at its top edge.
      const line = parseFloat(getComputedStyle(seam.current.parentElement ?? node).lineHeight) || 29;
      const end = Math.max(0, node.scrollHeight - node.clientHeight);
      const top = Math.max(0, Math.min(Math.round((seam.current.offsetTop - 2 * line) / line) * line, end));
      const still = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
        : false;
      if (typeof node.scrollTo === 'function') {
        node.scrollTo({ top, behavior: still ? 'auto' : 'smooth' });
      } else {
        node.scrollTop = top;
      }
      // Light means "as spoken" here, so nothing dims the tidied words above: the edge that fades is the
      // lower one, where the words as spoken go on. At the very end it is the card as it always was.
      const atEnd = top >= end - 1;
      if (fade.current) fade.current.hidden = !atEnd || end <= 1;
      if (fadeBelow.current) fadeBelow.current.hidden = atEnd;
      return;
    }
    if (fadeBelow.current) fadeBelow.current.hidden = true;
    if (fade.current) fade.current.hidden = !long && node.scrollHeight <= node.clientHeight + 1;
  }, [long, running, settling, streamTidy, text, stash]);
  // What the card says about a cut-off take never points at words that are not there.
  const heard = Boolean(`${text}${stash}`.trim());
  const reasonCopy: Record<HoldInterruptReason, string> = heard
    ? {
        dropped: t('voice.interrupted.dropped'),
        failed: t('voice.interrupted.failed'),
        system: t('voice.interrupted.system'),
        cap: t('voice.interrupted.cap'),
        'send-failed': t('voice.interrupted.sendFailed'),
      }
    : {
        dropped: t('voice.interrupted.droppedEmpty'),
        failed: t('voice.interrupted.failedEmpty'),
        system: t('voice.interrupted.systemEmpty'),
        cap: t('voice.interrupted.capEmpty'),
        'send-failed': t('voice.interrupted.sendFailed'),
      };
  return (
    // The page right around the card is dimmed and blurred, strongest at its edge and clear a short
    // way out (`.voice-card-halo`), so the rest of the screen stays readable while the user talks
    // (owner decision, 2026-11-04). Every hold-to-talk draws this card, so they all share it.
    <div className="relative isolate w-full">
      <div className="voice-card-halo" aria-hidden="true" />
      <div
        className={clsx(
          'flex w-full flex-col gap-3 rounded-3xl border bg-surface p-4 transition-[color,background-color,border-color,box-shadow]',
          armed && 'border-destructive/40',
          (interrupted || nearCap) && 'border-gold/45',
          // Listening / locked, the card is floating and live at once: both shadows.
          !armed && !interrupted && !nearCap ? 'border-mint/35 shadow-elevation-2-live' : 'shadow-elevation-2',
        )}
      >
        <div className="flex items-center gap-2 text-xs">
          {to.avatar !== undefined ? (
            <BotAvatar avatar={to.avatar} name={to.name} size={22} />
          ) : (
            <span className="grid size-5.5 shrink-0 place-items-center rounded-full bg-surface-2 text-muted">
              <MessagesSquare className="size-3" />
            </span>
          )}
          <span className="min-w-0 flex-1 truncate font-semibold text-foreground">{to.title ?? t('voice.to', { name: to.name })}</span>
          {locked ? (
            <span
              className={clsx(
                'inline-flex h-6 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 font-bold',
                nearCap
                  ? 'border-gold/45 bg-gold-soft text-gold-ink'
                  : 'border-mint/40 bg-mint-soft text-mint-ink',
              )}
            >
              <span
                className={clsx(
                  'voice-rec-dot size-2 shrink-0 rounded-full',
                  nearCap ? 'bg-gold shadow-glow-dot-gold' : 'bg-mint shadow-glow-xs-mint',
                )}
                aria-hidden="true"
              />
              {t('voice.lockedChip')}
              <span className="font-mono font-semibold">{clock(seconds)}</span>
            </span>
          ) : interrupted ? (
            <span className="inline-flex h-6 shrink-0 items-center whitespace-nowrap rounded-full border border-gold/45 bg-gold-soft px-2.5 font-bold text-gold-ink">{t('voice.cutOff')}</span>
          ) : (
            <span className={clsx('shrink-0 whitespace-nowrap font-mono', armed ? 'text-destructive-ink' : 'text-muted')}>{clock(seconds)}</span>
          )}
        </div>
        <div className="relative">
          <div ref={scroller} className={clsx('relative max-h-40', running ? 'overflow-hidden' : 'overflow-y-auto')} aria-live="polite">
            <p className={clsx('min-h-14 text-lg leading-relaxed break-words', settling && 'whitespace-pre-wrap', armed && 'opacity-60 line-through decoration-destructive/60')}>
              {text || stash ? (
                <>
                  <span data-voice-tidied="" className="text-foreground">{text}</span>
                  <span ref={seam} data-voice-seam="" />
                  <span data-voice-raw="" className="text-muted">{stash}</span>
                </>
              ) : showWeakConnection ? (
                <span className="text-muted" role="status">{t('voice.weakConnection')}</span>
              ) : (
                <span className="text-muted">
                  {running ? t(micStarting ? 'voice.starting' : 'pet.voice.listening') : t('voice.noText')}
                </span>
              )}
            </p>
          </div>
          <div ref={fade} hidden className="pointer-events-none absolute inset-x-0 top-0 h-10 bg-linear-to-b from-surface to-transparent" aria-hidden="true" />
          <div ref={fadeBelow} hidden data-voice-fade-below="" className="pointer-events-none absolute inset-x-0 bottom-0 h-10 bg-linear-to-t from-surface to-transparent" aria-hidden="true" />
        </div>
        {phase === 'settling' && (
          <div className="flex items-center gap-3 text-xs text-mint-ink">
            <VoiceMeter level={level} mode="settling" />
            {t('pet.voice.finishing')}
            {onCancel && (
              <>
                <span className="flex-1" />
                <VoiceClose label={t('voice.cancelSettling')} onClick={onCancel} />
              </>
            )}
          </div>
        )}
        {interrupted && (
          <div className="flex flex-col gap-3">
            <div className="flex items-start gap-2 text-xs leading-relaxed text-foreground">
              <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-gold-ink" />
              {reasonCopy[reason]}
            </div>
            {actions && <div className="flex justify-end gap-2">{actions}</div>}
          </div>
        )}
        {running && !armed && captureState === 'no_sound' && (
          <div className="flex items-center gap-1.5 text-xs text-gold-ink" role="status">
            <MicOff className="size-3.5 shrink-0" />
            {t('voice.noSoundNow')}
          </div>
        )}
        {showWeakConnection && Boolean(text || stash) && (
          <div className="flex items-center gap-1.5 text-xs text-muted" role="status">
            <CloudOff className="size-3.5 shrink-0" />
            {t('voice.weakConnection')}
          </div>
        )}
        {running && !armed && captureState !== 'no_sound' && !showWeakConnection && liveUnavailable && (
          <div className="flex items-center gap-1.5 text-xs text-muted" role="status">
            <CloudOff className="size-3.5 shrink-0" />
            {t('voice.liveUnavailable')}
          </div>
        )}
        {running && (captureState === 'recorder' && !armed && !micStarting
          ? <VoiceRecordingMark />
          : (
            <VoiceMeter
              level={captureState === 'no_sound' ? NO_SOUND_LEVEL : level}
              mode={armed ? 'armed' : micStarting ? 'starting' : 'live'}
              fill
            />
          ))}
      </div>
    </div>
  );
}

/** The card's default actions for an interrupted take: discard, retry (when the recording can be
 *  transcribed again), send what was heard. */
export function VoiceInterruptedActions({
  canRetry,
  canSend,
  onDiscard,
  onRetry,
  onSend,
}: {
  canRetry: boolean;
  canSend: boolean;
  onDiscard: () => void;
  onRetry: () => void;
  onSend: () => void;
}) {
  const { t } = useTranslation();
  return (
    <>
      <Button type="button" variant="ghost" size="sm" className="mr-auto" onClick={onDiscard}>
        {t('voice.discard')}
      </Button>
      {canRetry && (
        <Button type="button" variant="outline" size="sm" className="gap-1.5" onClick={onRetry}>
          <RotateCcw className="size-3.5" />
          {t('voice.retry')}
        </Button>
      )}
      <Button type="button" variant="brand" size="sm" className="gap-1.5" disabled={!canSend} onClick={onSend}>
        <Send className="size-3.5" />
        {t('voice.send')}
      </Button>
    </>
  );
}

/** Whatever else a hold lays over the page (the cancel target and its hint, a mouse's hint, the
 *  attachments note), in the card's halo made small (`.voice-overlay-halo`, owner request
 *  2026-11-05): the page under it dims and blurs, so overlay text never sits on the page's own
 *  text. The halo is drawn behind `children`, never over their own background. */
/** Where the finger goes to cancel, and the hint. Armed, it fills red and says "Release to cancel".
 *  One halo for both, shaped to them (`.voice-cancel-halo`), so neither part's halo blurs the other. */
export function VoiceCancelTarget({ armed, hint }: { armed: boolean; hint?: ReactNode }) {
  const { t } = useTranslation();
  return (
    <VoiceHalo shape="cancel">
      <div className="flex flex-col items-center gap-2">
        <span
          className={clsx(
            'grid size-14 place-items-center rounded-full border transition-[transform,scale,background-color,border-color,color,box-shadow]',
            armed ? 'scale-110 border-destructive bg-destructive text-primary-foreground shadow-elevation-2' : 'border-edge bg-field text-muted',
          )}
        >
          <X className="size-6" />
        </span>
        <span className={clsx('flex items-center gap-1 text-xs font-semibold', armed ? 'text-destructive-ink' : 'text-muted')}>
          {armed ? t('voice.releaseToCancel') : hint ?? (
            <>
              <ChevronUp className="size-3.5" />
              {t('voice.slideToCancel')}
            </>
          )}
        </span>
      </div>
    </VoiceHalo>
  );
}

/** Avatar entry's in-place edit card: the preview card becomes an editable text field with Cancel
 *  and Send, showing `整理中…` while the tidy pass finishes. */
export function VoiceEditCard({
  to,
  value,
  onChange,
  settling,
  sending = false,
  onCancel,
  onSend,
  inputRef,
}: {
  to: VoiceTarget;
  value: string;
  onChange: (next: string) => void;
  settling: boolean;
  sending?: boolean;
  onCancel: () => void;
  onSend: () => void;
  inputRef?: React.RefObject<HTMLTextAreaElement | null>;
}) {
  const { t } = useTranslation();
  const localRef = useRef<HTMLTextAreaElement | null>(null);
  const textareaRef = inputRef ?? localRef;
  // Once the tidied words land (leaving settling), focus with the caret at the end.
  useEffect(() => {
    if (settling || sending) return;
    const frame = requestAnimationFrame(() => {
      const node = textareaRef.current;
      if (!node) return;
      node.focus({ preventScroll: true });
      node.setSelectionRange(node.value.length, node.value.length);
      node.scrollTop = node.scrollHeight;
    });
    return () => cancelAnimationFrame(frame);
  }, [sending, settling, textareaRef]);
  const label = to.title ?? t('voice.to', { name: to.name });
  const fieldLabel = to.name ? t('voice.editField', { name: to.name }) : label;
  return (
    <div className="relative isolate w-full" role="dialog" aria-label={label}>
      <div className="voice-card-halo" aria-hidden="true" />
      <div className="flex w-full flex-col gap-3 rounded-3xl border border-mint/35 bg-surface p-4 shadow-elevation-2-live">
        <div className="flex items-center gap-2 text-xs">
          {to.avatar !== undefined ? (
            <BotAvatar avatar={to.avatar} name={to.name} size={22} />
          ) : (
            <span className="grid size-5.5 place-items-center rounded-full bg-surface-2 text-muted">
              <MessagesSquare className="size-3" />
            </span>
          )}
          <span className="min-w-0 truncate font-semibold text-foreground">{label}</span>
          <span className="flex-1" />
          {settling && (
            <span className="inline-flex items-center gap-1.5 font-mono text-mint-ink">
              <Loader2 className="size-3.5 animate-spin" />
              {t('voice.tidying')}
            </span>
          )}
        </div>
        <textarea
          ref={textareaRef}
          rows={3}
          aria-label={fieldLabel}
          readOnly={sending}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && value.trim() && !settling && !sending) {
              event.preventDefault();
              onSend();
            }
          }}
          placeholder={settling ? t('voice.tidying') : ''}
          className="min-h-24 max-h-[40vh] w-full resize-none border-0 bg-transparent p-0 text-lg leading-relaxed text-foreground caret-mint outline-none select-text placeholder:text-muted"
        />
        <div className="flex items-center gap-2">
          <button
            type="button"
            aria-label={t('voice.cancel')}
            disabled={sending}
            onClick={onCancel}
            className="grid size-11 place-items-center rounded-full text-muted transition active:bg-field-hover disabled:opacity-40"
          >
            <X className="size-5.5" />
          </button>
          <button
            type="button"
            disabled={!value.trim() || settling || sending}
            onClick={onSend}
            className="ml-auto inline-flex h-11 items-center gap-1.5 rounded-full bg-primary px-5 text-[15px] font-bold text-primary-foreground shadow-glow-sm-mint transition active:scale-96 disabled:opacity-40 disabled:shadow-none"
          >
            {sending ? <Loader2 className="size-4 animate-spin" /> : <Send className="size-4" />}
            {t('voice.send')}
          </button>
        </div>
      </div>
    </div>
  );
}
