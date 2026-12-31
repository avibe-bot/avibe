import { useCallback, useContext, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';

import { AttachmentDownloadContext, AttachmentDownloadStackContext } from './attachment-download-context';
import { DownloadProgressToast, DownloadToastStack } from './download-progress-toast';
import {
  ATTACHMENT_PROGRESS_EVENT, attachmentAttemptId, attachmentMediaUrl, attachmentTransport,
  handoffAttachment, handoffBufferedAttachment, positiveBytes, progress, readNativeDownload, receiveAttachment,
  type Attachment, type DownloadState,
} from '@/lib/attachmentDownload';
import { isDesktopViewport, useIsDesktop } from '@/lib/useIsDesktop';

const HANDOFF_MS = 3_000;
const RESULT_MS = 6_000;
const ACTIONABLE_RESULT_MS = 14_000;
const ACTION_REPLY_MS = 1_500;
const NATIVE_START_MS = 8_000;

type Attempt = {
  id: string;
  key: string;
  attachment: Attachment;
  state: DownloadState;
  abort: AbortController;
  nativePending: boolean;
  timer?: number;
  completionClock?: { remaining: number; start?: number };
  actionReply?: number;
  actionUnavailable?: boolean;
  hidden?: boolean;
  shareFile?: File;
  sharing?: boolean;
};

/** The authorized surface owns attempts; a composer only provides their visual anchor. */
export function AttachmentDownloads({ children, chatOnly = false, stackClassName, hitRegion, scope }: {
  children: ReactNode;
  chatOnly?: boolean;
  stackClassName?: string;
  hitRegion?: boolean;
  /** Changing the scope aborts and clears downloads without remounting `children`. */
  scope?: string | null;
}) {
  const attempts = useRef(new Map<string, Attempt>());
  const wide = useIsDesktop();
  const [visible, setVisible] = useState<Attempt[]>([]);
  const [previousScope, setPreviousScope] = useState(scope);
  if (previousScope !== scope) {
    setPreviousScope(scope);
    setVisible([]);
  }
  const paint = useCallback(() => {
    setVisible([...attempts.current.values()].filter((entry) => !entry.hidden).map((entry) => ({ ...entry })));
  }, []);

  const forget = useCallback((entry: Attempt) => {
    if (attempts.current.get(entry.key) !== entry) return;
    window.clearTimeout(entry.timer);
    window.clearTimeout(entry.actionReply);
    entry.abort.abort();
    entry.shareFile = undefined;
    attempts.current.delete(entry.key);
    paint();
  }, [paint]);

  const resumeCompletion = useCallback((entry: Attempt) => {
    const clock = entry.completionClock;
    if (!clock || clock.start !== undefined) return;
    clock.start = performance.now();
    entry.timer = window.setTimeout(() => forget(entry), clock.remaining);
  }, [forget]);

  const pauseCompletion = useCallback((entry: Attempt) => {
    const clock = entry.completionClock;
    if (!clock || clock.start === undefined) return;
    clock.remaining = Math.max(0, clock.remaining - (performance.now() - clock.start));
    clock.start = undefined;
    window.clearTimeout(entry.timer);
  }, []);

  const update = useCallback((entry: Attempt, state: DownloadState) => {
    if (attempts.current.get(entry.key) !== entry) return;
    entry.state = state;
    if (state.kind !== 'downloading') {
      entry.nativePending = false;
      window.clearTimeout(entry.timer);
      if (state.kind !== 'shareReady' && !(state.kind === 'failed' && state.reason === 'share')) {
        entry.shareFile = undefined;
      }
      if (entry.hidden) {
        forget(entry);
        return;
      }
      if (state.kind === 'saved' && state.actions) {
        entry.completionClock = { remaining: isDesktopViewport() ? ACTIONABLE_RESULT_MS : RESULT_MS };
        resumeCompletion(entry);
      } else if (state.kind !== 'failed' && state.kind !== 'shareReady') {
        entry.timer = window.setTimeout(() => forget(entry), state.kind === 'handoff' ? HANDOFF_MS : RESULT_MS);
      }
    }
    if (!entry.hidden) paint();
  }, [forget, paint, resumeCompletion]);

  const onCompletionInteraction = useCallback((id: string, paused: boolean) => {
    const entry = [...attempts.current.values()].find((item) => item.state.kind === 'saved' && item.state.actions?.id === id);
    if (!entry) return;
    if (paused && isDesktopViewport()) pauseCompletion(entry);
    else resumeCompletion(entry);
  }, [pauseCompletion, resumeCompletion]);

  useLayoutEffect(() => {
    if (wide) return;
    for (const entry of attempts.current.values()) {
      if (!entry.completionClock) continue;
      pauseCompletion(entry);
      entry.completionClock.remaining = Math.min(entry.completionClock.remaining, RESULT_MS);
      resumeCompletion(entry);
    }
  }, [wide, pauseCompletion, resumeCompletion]);

  const finishAction = useCallback((entry: Attempt, ok: boolean) => {
    if (attempts.current.get(entry.key) !== entry || entry.actionReply === undefined || entry.state.kind !== 'saved') return;
    window.clearTimeout(entry.actionReply);
    window.clearTimeout(entry.timer);
    entry.actionReply = undefined;
    entry.completionClock = undefined;
    entry.state = { ...entry.state, actions: undefined };
    entry.actionUnavailable = !ok;
    entry.timer = window.setTimeout(() => forget(entry), RESULT_MS);
    paint();
  }, [forget, paint]);

  const startAction = useCallback((id: string) => {
    const entry = [...attempts.current.values()].find((item) => item.state.kind === 'saved' && item.state.actions?.id === id);
    if (!entry || entry.actionReply !== undefined) return false;
    entry.actionReply = window.setTimeout(() => finishAction(entry, false), ACTION_REPLY_MS);
    return true;
  }, [finishAction]);

  const share = useCallback(async (entry: Attempt) => {
    const file = entry.shareFile;
    if (!file || entry.sharing) return;
    entry.sharing = true;
    try {
      const data = { files: [file] };
      if (typeof navigator.share !== 'function' || (navigator.canShare && !navigator.canShare(data))) {
        update(entry, { kind: 'failed', reason: 'share' });
        return;
      }
      if (navigator.userActivation?.isActive === false) {
        update(entry, { kind: 'shareReady' });
        return;
      }
      await navigator.share(data);
      update(entry, { kind: 'shared' });
    } catch (error) {
      const name = (error as Error | null)?.name;
      if (name === 'NotAllowedError' && entry.state.kind !== 'shareReady') {
        // WebKit may not expose userActivation. A fresh tap shares this File,
        // rather than refetching the same bytes and losing activation again.
        update(entry, { kind: 'shareReady' });
      } else if (name === 'AbortError') {
        update(entry, { kind: 'cancelled' });
      } else {
        update(entry, { kind: 'failed', reason: 'share' });
      }
    } finally {
      entry.sharing = false;
    }
  }, [update]);

  const start = useCallback((attachment: Attachment): boolean => {
    const url = attachmentMediaUrl(attachment.href);
    if (!url) return false;
    // Query hints do not change the file (the media proxy resolves by token).
    const key = url.pathname;
    const previous = attempts.current.get(key);
    if (previous?.shareFile && (previous.state.kind === 'shareReady' || previous.state.kind === 'failed')) {
      void share(previous);
      return true;
    }
    if (previous?.state.kind === 'downloading' || previous?.state.kind === 'handoff') {
      if (previous.hidden) {
        previous.hidden = false;
        paint();
      }
      return true;
    }
    if (previous) forget(previous);
    const transport = attachmentTransport(attachment.size);
    const entry: Attempt = {
      id: attachmentAttemptId(), key, attachment, abort: new AbortController(),
      nativePending: transport === 'native', state: { kind: 'downloading' },
    };
    attempts.current.set(key, entry);
    paint();
    if (transport === 'native' || transport === 'handoff') {
      if (transport === 'native') {
        // Usually the observer acknowledges before the first bytes. A window
        // that didn't receive the native operation still must not hang a toast.
        entry.timer = window.setTimeout(() => update(entry, { kind: 'handoff' }), NATIVE_START_MS);
      } else {
        update(entry, { kind: 'handoff' });
      }
      try {
        handoffAttachment(url, entry.nativePending ? entry.id : undefined);
      } catch {
        update(entry, { kind: 'failed', reason: 'save' });
      }
    } else {
      void receiveAttachment(url, attachment, transport, entry.abort.signal, (state) => update(entry, state))
        .then((result) => {
          if (entry.abort.signal.aborted) return;
          switch (result.kind) {
            case 'failed': update(entry, result); break;
            case 'share':
              entry.shareFile = result.file;
              void share(entry);
              break;
            case 'buffer':
              handoffBufferedAttachment(result.blob, result.filename);
              update(entry, { kind: 'handoff' });
              break;
            case 'handoff':
              handoffAttachment(url);
              update(entry, { kind: 'handoff' });
              break;
          }
        }).catch(() => update(entry, { kind: 'failed', reason: 'save' }));
    }
    return true;
  }, [forget, paint, share, update]);

  useLayoutEffect(() => {
    void scope;
    const entries = attempts.current;
    // This is a delivery filter, not a permission check. Native still checks
    // origin, document/runtime, and its existing download policy.
    const owns = (id: string) => [...entries.values()].some((entry) => entry.nativePending && entry.id === id);
    const receive = (event: Event) => {
      const report = readNativeDownload((event as CustomEvent<unknown>).detail);
      if (!report) return;
      for (const entry of entries.values()) {
        if (!entry.nativePending || entry.id !== report.id) continue;
        window.clearTimeout(entry.timer);
        const { state } = report;
        if (state?.kind === 'downloading' && state.received) {
          if ((entry.state.kind === 'downloading' ? entry.state.received ?? 0 : 0) > state.received) return;
          update(entry, progress(state.received, positiveBytes(entry.attachment.size), state.total));
        } else if (state) {
          update(entry, state);
        }
        return;
      }
    };
    const clear = () => {
      for (const entry of entries.values()) {
        window.clearTimeout(entry.timer);
        window.clearTimeout(entry.actionReply);
        entry.abort.abort();
        entry.shareFile = undefined;
      }
      entries.clear();
    };
    const leavePage = () => { clear(); paint(); };
    const receiveAction = (event: Event) => {
      const detail: unknown = (event as CustomEvent<unknown>).detail;
      if (!detail || typeof detail !== 'object') return;
      const { id, ok } = detail as Record<string, unknown>;
      if (typeof id !== 'string' || typeof ok !== 'boolean') return;
      for (const entry of entries.values()) {
        if (entry.state.kind === 'saved' && entry.state.actions?.id === id) {
          finishAction(entry, ok);
          return;
        }
      }
    };
    window.__avibeOwnsAttachmentAttempt = owns;
    window.addEventListener(ATTACHMENT_PROGRESS_EVENT, receive);
    window.addEventListener('avibe:attachment-action-result', receiveAction);
    window.addEventListener('pagehide', leavePage);
    return () => {
      clear();
      if (window.__avibeOwnsAttachmentAttempt === owns) delete window.__avibeOwnsAttachmentAttempt;
      window.removeEventListener(ATTACHMENT_PROGRESS_EVENT, receive);
      window.removeEventListener('avibe:attachment-action-result', receiveAction);
      window.removeEventListener('pagehide', leavePage);
    };
  }, [scope, paint, update, finishAction]);

  const controls = useMemo(() => ({ start, chatOnly }), [start, chatOnly]);
  return (
    <AttachmentDownloadContext.Provider value={controls}>
      <AttachmentDownloadStackContext.Provider value={visible.length > 0 ? (
        <DownloadToastStack className={stackClassName} avoidMini={!hitRegion}>
          {visible.map((entry) => {
            const dismiss = () => {
              const current = attempts.current.get(entry.key);
              if (current?.id !== entry.id) return;
              if (current.state.kind === 'downloading' || current.state.kind === 'handoff') {
                current.hidden = true;
                paint();
              } else forget(current);
            };
            return <DownloadProgressToast key={entry.id} filename={entry.attachment.filename} state={entry.state} hitRegion={hitRegion}
              completionActions={wide && entry.state.kind === 'saved' ? entry.state.actions : undefined}
              actionUnavailable={entry.actionUnavailable}
              onCompletionAction={startAction}
              onCompletionInteraction={onCompletionInteraction}
              onDismiss={dismiss}
              onAction={entry.state.kind === 'shareReady' || entry.state.kind === 'failed'
                ? () => start(entry.attachment) : undefined}
            />;
          })}
        </DownloadToastStack>
      ) : null}>
        {children}
      </AttachmentDownloadStackContext.Provider>
    </AttachmentDownloadContext.Provider>
  );
}

/** Positions the stack at the live top edge of the composer, not the viewport. */
export function AttachmentDownloadAnchor({ children, className = 'relative shrink-0' }: {
  children: ReactNode;
  className?: string;
}) {
  const stack = useContext(AttachmentDownloadStackContext);
  return <div className={className}>{stack}{children}</div>;
}
