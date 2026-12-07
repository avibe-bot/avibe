import { apiFetch } from '@/lib/apiFetch';
import { isDesktopShell, isNativeAppWindow } from '@/lib/desktopShell';
import { inferFilename, recoverFromExpiredSession, serverFilename } from '@/lib/downloadMedia';
import { hasNativeCapability, isNativeShell } from '@/lib/native';
import { isIosDevice, isStandalonePwa } from '@/lib/platform';

declare global {
  interface Window {
    readonly __AVIBE_ATTACHMENT_PROGRESS__?: 1;
    readonly __AVIBE_ATTACHMENT_ACTIONS__?: 1;
    /** The native observer checks this document owns the attempt before delivering any result. */
    __avibeOwnsAttachmentAttempt?: (id: string) => boolean;
  }
}

export const ATTACHMENT_PROGRESS_EVENT = 'avibe:attachment-progress';
const ATTEMPT_PARAM = 'avibe_attempt';
const BROWSER_BUFFER_LIMIT = 16 * 1024 * 1024;
const BROWSER_BUFFER_SLOTS = 2;
let browserBuffers = 0;

export type Attachment = { filename: string; size?: number | null; href: string };
export type SavedAttachmentAction = 'open' | 'reveal';
export type SavedAttachmentActions = { id: string; platform: 'macos' | 'windows'; open: boolean };
export type DownloadFailure = 'connection' | 'unavailable' | 'save' | 'share' | 'interrupted';
export type DownloadState =
  | { kind: 'downloading'; received?: number; total?: number }
  | { kind: 'saved'; location?: string; directory?: string; inDownloads?: boolean; actions?: SavedAttachmentActions }
  | { kind: 'failed'; reason: DownloadFailure }
  | { kind: 'handoff' | 'exportReady' | 'shareReady' | 'shared' | 'cancelled' };

export function attachmentMediaUrl(href: string): URL | null {
  if (!/^\/api\/media\/[A-Za-z0-9_-]+(?:[?#]|$)/.test(href)) return null;
  const url = new URL(href, window.location.href);
  url.hash = '';
  return url;
}

export function positiveBytes(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? value : undefined;
}

export function progress(received: number, preferredTotal?: number, observedTotal?: number): DownloadState {
  const total = positiveBytes(preferredTotal) ?? positiveBytes(observedTotal);
  return { kind: 'downloading', received, total: total && total >= received ? total : undefined };
}

export function attachmentTransport(size?: number | null) {
  if (window.__AVIBE_ATTACHMENT_PROGRESS__ === 1
    || (hasNativeCapability('attachmentProgress') && window.location.protocol === 'https:')) return 'native';
  if (isNativeShell() || isDesktopShell() || isNativeAppWindow() || window.__AVIBE_DESKTOP_PET__) return 'handoff';
  if (isIosDevice()) return isStandalonePwa() ? 'share' : 'handoff';
  return positiveBytes(size) && Number(size) <= BROWSER_BUFFER_LIMIT && browserBuffers < BROWSER_BUFFER_SLOTS
    && typeof TransformStream === 'function' && typeof URL.createObjectURL === 'function'
    ? 'buffer' : 'handoff';
}

export function readNativeDownload(detail: unknown): { id: string; state?: DownloadState } | null {
  if (!detail || typeof detail !== 'object') return null;
  const event = detail as Record<string, unknown>;
  if (typeof event.id !== 'string' || !/^[a-f0-9]{32}$/.test(event.id)) return null;
  const { id } = event;
  switch (event.kind) {
    case 'started': return { id };
    case 'progress': {
      const received = positiveBytes(event.received);
      return received ? { id, state: progress(received, undefined, positiveBytes(event.total)) } : null;
    }
    case 'saved': return {
      id,
      state: {
        kind: 'saved',
        inDownloads: event.inDownloads === true,
        location: typeof event.location === 'string' && event.location ? event.location : undefined,
        directory: typeof event.directory === 'string' && event.directory ? event.directory : undefined,
        actions: readSavedActions(event.actions),
      },
    };
    case 'failed': return {
      id,
      state: { kind: 'failed', reason: event.reason === 'connection' || event.reason === 'unavailable'
        || event.reason === 'interrupted' ? event.reason : 'save' },
    };
    case 'cancelled':
    case 'exportReady': return { id, state: { kind: event.kind } };
    default: return null;
  }
}

function readSavedActions(value: unknown): SavedAttachmentActions | undefined {
  if (window.__AVIBE_ATTACHMENT_ACTIONS__ !== 1 || isNativeShell()
      || !isDesktopShell() || !value || typeof value !== 'object') return;
  const { id, platform, open } = value as Record<string, unknown>;
  if (typeof id === 'string' && /^[a-f0-9]{32}$/.test(id)
      && (platform === 'macos' || platform === 'windows') && typeof open === 'boolean') {
    return { id, platform, open };
  }
}

export function attachmentAttemptId(): string {
  // getRandomValues also works on HTTP local instances.
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('');
}

export function handoffAttachment(url: URL, attempt?: string): void {
  const target = new URL(url);
  target.searchParams.set('download', '1');
  if (attempt) target.searchParams.set(ATTEMPT_PARAM, attempt);
  else target.searchParams.delete(ATTEMPT_PARAM);
  clickDownload(target.href);
}

function clickDownload(href: string, filename = ''): void {
  const link = document.createElement('a');
  link.href = href;
  link.download = filename;
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
  }
}

type TransferResult =
  | { kind: 'share'; file: File }
  | { kind: 'buffer'; blob: Blob; filename: string }
  | { kind: 'handoff' }
  | { kind: 'failed'; reason: DownloadFailure };

export async function receiveAttachment(
  url: URL,
  attachment: Attachment,
  transport: 'share' | 'buffer',
  signal: AbortSignal,
  onProgress: (state: DownloadState) => void,
): Promise<TransferResult> {
  const buffered = transport === 'buffer';
  if (buffered) browserBuffers += 1;
  try {
    // No response cloning / single-flight fan-out: the transfer has one body
    // reader. If auth redirects, recover on the current page, never the file.
    const response = await apiFetch(url, {
      mode: 'same-origin',
      credentials: 'same-origin',
      headers: { Accept: '*/*' },
      redirect: 'manual',
      cache: 'no-store',
      signal,
    });
    if (response.type === 'opaqueredirect' || response.status === 401) {
      if (!signal.aborted) recoverFromExpiredSession();
      return { kind: 'failed', reason: 'unavailable' };
    }
    const disposition = response.headers.get('Content-Disposition');
    if (response.status !== 200 || !disposition || !/^(inline|attachment)(?:;|$)/i.test(disposition)) {
      void response.body?.cancel().catch(() => undefined);
      return { kind: 'failed', reason: response.status >= 500 ? 'connection' : 'unavailable' };
    }
    const contentLength = response.headers.get('Content-Length');
    const length = !response.headers.get('Content-Encoding') && contentLength && /^\d+$/.test(contentLength)
      ? positiveBytes(Number(contentLength)) : undefined;
    if (buffered && (!response.body || (length && length > BROWSER_BUFFER_LIMIT))) {
      void response.body?.cancel().catch(() => undefined);
      return { kind: 'handoff' };
    }
    let received = 0;
    let overflow = false;
    let lastUpdate = -Infinity;
    const mime = response.headers.get('Content-Type') || 'application/octet-stream';
    const blob = await (response.body && typeof TransformStream === 'function'
      ? new Response(response.body.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
        transform(chunk, controller) {
          received += chunk.byteLength;
          // Metadata selects the path; the actual body enforces the memory limit.
          if (buffered && received > BROWSER_BUFFER_LIMIT) {
            overflow = true;
            controller.error(new Error('Attachment exceeded the browser buffer limit'));
            return;
          }
          const now = performance.now();
          if (received && (now - lastUpdate >= 100 || received === length)) {
            lastUpdate = now;
            onProgress(progress(received, positiveBytes(attachment.size), length || undefined));
          }
          controller.enqueue(chunk);
        },
      })), { headers: { 'Content-Type': mime } }).blob().catch((error: unknown) => {
        if (overflow) return null;
        throw error;
      })
      : response.blob());
    if (!blob) return { kind: 'handoff' };
    if (length && length !== blob.size) return { kind: 'failed', reason: 'connection' };
    const filename = serverFilename(response) || inferFilename(blob.type, attachment.filename);
    return buffered
      ? { kind: 'buffer', blob, filename }
      : { kind: 'share', file: new File([blob], filename, { type: blob.type || 'application/octet-stream' }) };
  } catch {
    return { kind: 'failed', reason: 'connection' };
  } finally {
    if (buffered) browserBuffers -= 1;
  }
}

export function handoffBufferedAttachment(blob: Blob, filename: string): void {
  const href = URL.createObjectURL(blob);
  browserBuffers += 1;
  try {
    clickDownload(href, filename);
  } finally {
    // Give the browser time to resolve the object URL before releasing the blob.
    window.setTimeout(() => {
      URL.revokeObjectURL(href);
      browserBuffers -= 1;
    }, 30_000);
  }
}
