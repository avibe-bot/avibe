import { desktopVoiceLock } from '@/lib/desktopVoiceLock';
import { useEffect, useReducer, useRef, useState } from 'react';
import { AudioLines, FileHeadphone, FileX, Loader2, PenLine, RotateCcw, Send, Trash2 } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import {
  deleteVoiceTake,
  heldVoiceTakes,
  isVoiceTakeDeleted,
  isVoiceTakeLanding,
  isVoiceTakeLive,
  landVoiceTake,
  readVoiceTakes,
  setVoiceTakeClientMessageId,
  subscribeVoiceTakes,
  voiceTakeDurationMs,
  voiceTakeFreed,
  type VoiceTake,
} from '@/lib/voiceTakeStore';
import { consumeCertainSendRefusal } from '@/lib/voiceSendIdentity';
import { clientMessageMetadata, newClientMessageId } from '../workbench/usePendingSends';
import {
  isRetryingVoiceTake,
  keptVoiceTakeHasAudio,
  retryKeptVoiceTake,
  subscribeVoiceTakeRetries,
} from '@/lib/voiceTakeRetry';
import { Button } from '../ui/button';
import { askVoiceConsent, knownVoiceConsent, useVoiceConsent } from '@/lib/voiceConsent';

// The takes kept on this device whose words have not landed yet (lib/voiceTakeStore), as small
// items above the composer of the conversation they were spoken into (ui/design:
// composer/pending-voice/*). One with no text yet retries on its own when the page comes back
// online or to the front, and on request; one transcribed waits to be put in the draft or sent.
// Each stays until the reader acts: nothing here discards a take by itself.

const clock = (ms: number) => {
  const seconds = Math.max(0, Math.round(ms / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
};

/** One kept take as drawn: what it holds, and what can be done with it. */
export type PendingVoiceItemProps = {
  take: Pick<VoiceTake, 'status' | 'text' | 'intent' | 'segments' | 'truncated'>;
  /** Being transcribed now. */
  retrying?: boolean;
  /** The last attempt failed (as opposed to never tried in this page). */
  failed?: boolean;
  onRetry?: () => void;
  onDiscard?: () => void;
  onInsert?: () => void;
  /** Absent where the words can only go into a draft. */
  onSend?: () => void;
};

/** A kept take: no text yet (retry, or discard), or text that has not landed (put it in the
 *  draft, send it, or discard). Props only, so a design frame draws it as shipped. It does not
 *  say who the take was spoken to: it sits above that conversation's own composer. Its icon says
 *  what is on the device: the words (mint), saved audio waiting for them (amber), or nothing
 *  that could be saved (amber). */
export function PendingVoiceItem({ take, retrying = false, failed = false, onRetry, onDiscard, onInsert, onSend }: PendingVoiceItemProps) {
  const { t } = useTranslation();
  const ready = take.status === 'transcribed' && Boolean(take.text?.trim());
  const hasAudio = keptVoiceTakeHasAudio(take);
  const note = retrying
    ? t('voice.pending.retrying')
    : !hasAudio
      ? t('voice.pending.lost')
      : failed
        ? t('voice.pending.failed')
        : t('voice.pending.waiting');
  const discard = (
    <Button type="button" variant="ghost" size="icon" className="size-8 shrink-0 text-muted" aria-label={t('voice.discard')} onClick={onDiscard}>
      <Trash2 className="size-4" />
    </Button>
  );
  return (
    <div
      role="status"
      className={clsx(
        'flex w-full flex-col gap-1.5 rounded-2xl border bg-surface py-2 pr-2 pl-3.5 shadow-elevation-2',
        ready ? 'border-mint/35' : 'border-gold/45',
      )}
    >
      {/* What does not fit beside the words goes under them: a narrow phone, English, larger text. */}
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1.5 text-xs">
        <span className="flex min-w-0 items-center gap-2">
          {ready
            ? <AudioLines className="size-4 shrink-0 text-mint-ink" />
            : hasAudio
              ? <FileHeadphone className="size-4 shrink-0 text-gold-ink" />
              : <FileX className="size-4 shrink-0 text-gold-ink" />}
          <span className="min-w-0 font-semibold text-foreground">
            {ready ? t('voice.pending.ready') : t('voice.pending.title')}
          </span>
          <span className="shrink-0 font-mono text-muted">{clock(voiceTakeDurationMs(take))}</span>
        </span>
        {!ready && (
          <span className="ml-auto flex shrink-0 items-center gap-2">
            {discard}
            {hasAudio && (
              <Button type="button" variant="outline" size="sm" className="shrink-0 gap-1.5" disabled={retrying} onClick={onRetry}>
                {retrying ? <Loader2 className="size-3.5 animate-spin" /> : <RotateCcw className="size-3.5" />}
                {t('voice.retry')}
              </Button>
            )}
          </span>
        )}
      </div>
      {ready ? (
        <>
          <p className="line-clamp-2 pr-1.5 text-sm leading-relaxed text-foreground">{take.text}</p>
          {take.truncated && <p className="pr-1.5 text-xs leading-relaxed text-gold-ink">{t('voice.pending.truncated')}</p>}
          <div className="flex items-center justify-end gap-2">
            <span className="mr-auto -ml-2">{discard}</span>
            <Button type="button" variant={onSend ? 'ghost' : 'brand'} size="sm" className="gap-1.5" onClick={onInsert}>
              <PenLine className="size-3.5" />
              {t('voice.pending.insert')}
            </Button>
            {onSend && (
              <Button type="button" variant="brand" size="sm" className="gap-1.5" onClick={onSend}>
                <Send className="size-3.5" />
                {t('voice.send')}
              </Button>
            )}
          </div>
        </>
      ) : (
        <p className="pr-1.5 pb-0.5 text-xs leading-relaxed text-muted">{note}</p>
      )}
    </div>
  );
}

/** The kept takes for `target` that no live surface of this page holds, kept current. */
function useKeptVoiceTakes(target: string | null): VoiceTake[] {
  const [read, setRead] = useState<{ target: string; takes: VoiceTake[] } | null>(null);
  const [, refresh] = useReducer((count: number) => count + 1, 0);
  useEffect(() => {
    if (!target) return;
    let alive = true;
    const stop = new AbortController();
    const waiting = new Set<string>();
    const read = () => {
      // A take another document holds (still recording or finalizing it, or recovering it) is
      // that document's; one this document is recovering stays, with its progress.
      void Promise.all([readVoiceTakes(target), heldVoiceTakes()]).then(([found, held]) => {
        if (!alive) return;
        setRead({ target, takes: found.filter((take) => !held.has(take.id) || isRetryingVoiceTake(take.id)) });
        // It comes back here once that document lets go of it, or goes away without a word
        // (closed, crashed): wait on its lock rather than on a message it may never send.
        for (const take of found) {
          if (!held.has(take.id) || waiting.has(take.id) || isVoiceTakeLive(take.id) || isRetryingVoiceTake(take.id)) continue;
          waiting.add(take.id);
          void voiceTakeFreed(take.id, stop.signal).then(() => {
            waiting.delete(take.id);
            if (alive) read();
          });
        }
      });
    };
    const onTakeChange = () => {
      refresh();
      read();
    };
    read();
    const offTakes = subscribeVoiceTakes(onTakeChange);
    const offRetries = subscribeVoiceTakeRetries(refresh);
    // Back to the page: another document (the pet, another tab) may have kept a take meanwhile.
    const onVisible = () => {
      if (document.visibilityState === 'visible') read();
    };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('online', read);
    return () => {
      alive = false;
      stop.abort();
      offTakes();
      offRetries();
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('online', read);
    };
  }, [target]);
  const takes = read && read.target === target ? read.takes : [];
  return takes.filter((take) => !isVoiceTakeLive(take.id) && !isVoiceTakeLanding(take.id) && !isVoiceTakeDeleted(take.id));
}

// Takes this document has already tried on its own once since it loaded.
const triedOnLoad = new Set<string>();

/** Transcribes the kept takes that have no text yet: each once when this page first shows it
 *  (a reload is a return; not one the reader set aside, whose words they stopped waiting for),
 *  and all of them again whenever the page comes back online or to the front. Never while the
 *  browser reports no network. */
function useAutoRetry(takes: VoiceTake[], onFailed: (id: string) => void) {
  const retryAll = useRef<(only?: (take: VoiceTake) => boolean) => void>(() => undefined);
  // Re-rendered when this account's voice answer is known or changes: a kept take is sent again
  // only after it said yes (ui/design: composer/voice-consent/*).
  useVoiceConsent();
  useEffect(() => {
    retryAll.current = (only) => {
      if (!desktopVoiceLock.allowed()) return;
      if (typeof navigator !== 'undefined' && navigator.onLine === false) return;
      if (knownVoiceConsent() !== 'granted') return;
      for (const take of takes) {
        if (take.status === 'transcribed' || isRetryingVoiceTake(take.id) || !keptVoiceTakeHasAudio(take)) continue;
        if (only && !only(take)) continue;
        // An online/visible attempt also satisfies the initial attempt. Otherwise
        // a render with the old pending row can start it again as that run ends.
        triedOnLoad.add(take.id);
        void retryKeptVoiceTake(take).catch(() => onFailed(take.id));
      }
    };
    retryAll.current((take) => {
      if (take.setAside || triedOnLoad.has(take.id)) return false;
      return true;
    });
  });
  useEffect(() => {
    const onOnline = () => retryAll.current();
    const onVisible = () => {
      if (document.visibilityState === 'visible') retryAll.current();
    };
    window.addEventListener('online', onOnline);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      window.removeEventListener('online', onOnline);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, []);
}

/**
 * The pending voice items for one conversation's composer. `onInsert` puts words into its draft
 * (false when the draft cannot take them now); `onSend` sends them as a spoken message, offered
 * for takes that were meant to be sent.
 */
export function PendingVoiceTakes({
  target,
  onInsert,
  onSend,
  readSendMetadata,
}: {
  target: string | null;
  onInsert: (text: string) => boolean;
  onSend?: (text: string, extraMetadata?: Record<string, unknown> | null) => Promise<boolean>;
  /** Extra metadata captured synchronously inside the Send click, before the async take claim. */
  readSendMetadata?: () => Record<string, unknown> | null | undefined;
}) {
  const takes = useKeptVoiceTakes(target);
  const [failed, setFailed] = useState<ReadonlySet<string>>(() => new Set());
  const markFailed = (id: string) => setFailed((current) => new Set(current).add(id));
  useAutoRetry(takes, markFailed);
  if (!takes.length) return null;
  return (
    <div className="flex w-full max-w-xl flex-col gap-2">
      {takes.map((take) => {
        const text = take.text?.trim() ?? '';
        return (
          <PendingVoiceItem
            key={take.id}
            take={take}
            retrying={isRetryingVoiceTake(take.id)}
            failed={failed.has(take.id)}
            onRetry={() => {
              if (!desktopVoiceLock.allowed()) return;
              if (knownVoiceConsent() !== 'granted') {
                askVoiceConsent();
                return;
              }
              void retryKeptVoiceTake(take).then(
                () => setFailed((current) => {
                  const next = new Set(current);
                  next.delete(take.id);
                  return next;
                }),
                () => markFailed(take.id),
              );
            }}
            onDiscard={() => void deleteVoiceTake(take.id)}
            // Once, across documents: another tab showing the same take cannot land it again.
            onInsert={() => {
              if (desktopVoiceLock.allowed() && text) void landVoiceTake(take.id, () => desktopVoiceLock.allowed() && onInsert(text));
            }}
            onSend={onSend && take.intent === 'send'
              ? () => {
                  if (!desktopVoiceLock.allowed() || !text) return;
                  const extraMetadata = readSendMetadata?.() ?? null;
                  void landVoiceTake(take.id, async (stored) => {
                    if (!desktopVoiceLock.allowed()) return false;
                    const clientId = stored.clientMessageId || newClientMessageId();
                    if (!stored.clientMessageId) {
                      await setVoiceTakeClientMessageId(stored.id, clientId);
                    }
                    const metadata = {
                      ...(extraMetadata ?? {}),
                      ...clientMessageMetadata(clientId),
                    };
                    const sent = await onSend(text, metadata);
                    if (!sent && consumeCertainSendRefusal(clientId)) {
                      await setVoiceTakeClientMessageId(stored.id, undefined);
                    }
                    return sent;
                  });
                }
              : undefined}
          />
        );
      })}
    </div>
  );
}
