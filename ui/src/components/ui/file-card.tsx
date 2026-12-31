import * as React from 'react';
import { useTranslation } from 'react-i18next';
import { Download, Eye, File, FileArchive, FileAudio, FileText, FileVideo, Image as ImageIcon } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { apiFetch } from '@/lib/apiFetch';
import { isProxyMediaUrl } from '@/lib/mediaProxy';
import { handleMediaDownloadClick, mediaDownloadHref } from '@/lib/downloadMedia';
import { useFileViewer } from '@/components/ui/file-viewer-context';
import { useMediaSession } from '@/components/ui/media-session-context';
import { AttachmentDownloadContext } from '@/components/ui/attachment-download-context';
import { beginLocalStoreRead, readLocalStoreMediaMeta, recordLocalStoreMediaMeta } from '@/lib/localStore';
import { mediaKind, previewRenderKind, formatBytes } from '@/lib/filePreview';
import { cn } from '@/lib/utils';

// Download card for an agent-reply file that was rewritten to the same-origin
// media proxy (``/api/media/<token>``). Rendered by the shared
// Markdown renderer in place of a plain ``[label](proxy)`` link. The icon tile
// is tinted by file type; the type + size come from a lightweight ``/meta``
// fetch so we don't have to download the file to label it. Composed from the
// design-system ``Button`` (ghost/icon) rather than hand-rolled controls.

const IMAGE_EXT = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'avif', 'ico', 'heic', 'heif']);
const ARCHIVE_EXT = new Set(['zip', 'tar', 'gz', 'tgz', 'rar', '7z', 'bz2', 'xz']);
const DOC_EXT = new Set(['doc', 'docx', 'txt', 'md', 'rtf', 'csv', 'json', 'log', 'yaml', 'yml', 'xml', 'html']);

// Literal class strings (Tailwind can't see interpolated names) so the tint
// utilities are actually generated.
function kindOf(ext: string): { Icon: LucideIcon; tile: string } {
  const media = mediaKind('', null, ext);
  if (media === 'audio') return { Icon: FileAudio, tile: 'bg-violet/15 text-violet-ink' };
  if (media === 'video') return { Icon: FileVideo, tile: 'bg-cyan/15 text-cyan-ink' };
  if (IMAGE_EXT.has(ext)) return { Icon: ImageIcon, tile: 'bg-cyan/15 text-cyan-ink' };
  if (ARCHIVE_EXT.has(ext)) return { Icon: FileArchive, tile: 'bg-gold/15 text-gold-ink' };
  if (ext === 'pdf') return { Icon: FileText, tile: 'bg-cyan/15 text-cyan-ink' };
  if (DOC_EXT.has(ext)) return { Icon: FileText, tile: 'bg-violet/15 text-violet-ink' };
  return { Icon: File, tile: 'bg-mint/15 text-mint-ink' };
}

function nodeText(node: React.ReactNode): string {
  if (node == null || node === false || node === true) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (React.isValidElement(node)) return nodeText((node.props as { children?: React.ReactNode }).children);
  return '';
}

type Meta = { name?: string; ext?: string; size?: number | null; content_type?: string };

export const FileCard: React.FC<{
  /** Without it the file is only named: its bytes are not here, and there is nothing to press. */
  href?: string;
  children?: React.ReactNode;
  /** The caller knows the file (a letter's): nothing is asked, and nothing opens or plays here but by `onLook`. */
  known?: { size: number; onLook?: () => void };
  /** The row stands on a card already (a letter's paper): it is drawn without a box of its own. */
  plain?: boolean;
}> = ({ href: given, children, known, plain = false }) => {
  const href = given ?? '';
  const { t } = useTranslation();
  const viewer = useFileViewer();
  const sessionId = useMediaSession();
  const downloadAttachment = React.useContext(AttachmentDownloadContext);
  const label = nodeText(children).trim();
  // Metadata is keyed by the URL it describes: a reused card whose ``href`` changes must not render the
  // previous attachment's kind (e.g. mount a player on an unrelated token) before its own /meta lands.
  const [resolved, setResolved] = React.useState<{ href: string; meta: Meta } | null>(null);
  const meta: Meta | null = known ? { size: known.size } : resolved?.href === href ? resolved.meta : null;
  const asks = !known;

  React.useEffect(() => {
    // Only fetch metadata for our own media proxy — never auto-call an arbitrary
    // host that slipped into a non-proxy href.
    if (!asks || !isProxyMediaUrl(href)) return;
    let alive = true;
    let answered = false;
    // What the card showed when it was last seen in this conversation paints
    // while the request is out, and offline; the server's answer replaces it.
    if (sessionId) {
      void readLocalStoreMediaMeta(sessionId, href).then((stored) => {
        if (alive && !answered && stored) setResolved({ href, meta: stored });
      });
    }
    const ticket = sessionId ? beginLocalStoreRead(sessionId) : null;
    apiFetch(`${href}/meta`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!data) return;
        answered = true;
        if (alive) setResolved({ href, meta: data });
        if (ticket) void recordLocalStoreMediaMeta(ticket, href, data);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [href, sessionId, asks]);

  const ext = (meta?.ext || label.split('.').pop() || '').toLowerCase();
  const { Icon, tile } = kindOf(ext);
  const title = label || meta?.name || 'file';
  const metaLine = [ext ? ext.toUpperCase() : null, formatBytes(meta?.size) || null].filter(Boolean).join(' · ');
  // Show the preview ("eye") only for kinds we can render (gated on name + the
  // server's content-type). In-app preview is restricted to our own same-origin
  // proxy files — a non-proxy URL must never be auto-fetched (it'd leak the
  // viewer's network to a third-party host), so those keep a plain "open in new
  // tab" eye instead.
  const proxy = isProxyMediaUrl(href);
  // Gate the preview eye with the shared render classifier (not just the text-only previewKind) so the
  // chat offers in-app preview for every kind the kernel can render — PDF / Office / image included.
  const renderKind = previewRenderKind(meta?.name || label, meta?.content_type, meta?.ext);
  // Audio plays right in the card (a compact native player under the title row) — opening an overlay
  // just to press play adds a step. It needs the proxy URL (same-origin, cookie-authenticated, Range
  // capable) and the resolved /meta: a label alone is caller-controlled Markdown text, so a player is
  // never mounted (and never starts fetching) on the label's say-so. The eye stays for every other
  // previewable kind, including video.
  const inlineAudio = asks && proxy && meta !== null && renderKind === 'audio';
  const previewable = known ? Boolean(known.onLook) : renderKind !== null && !inlineAudio;

  return (
    <span
      className={cn(
        'my-1 inline-flex min-w-[240px] max-w-full flex-col gap-2 align-middle no-underline',
        !plain && 'rounded-[10px] border border-edge bg-surface-2 px-3 py-2.5 shadow-elevation-0',
      )}
    >
      <span className="flex min-w-0 items-center gap-3">
        <span className={cn('grid size-10 shrink-0 place-items-center rounded-lg', tile)}>
          <Icon className="size-5" />
        </span>
        <span className="flex min-w-0 flex-col">
          <span data-not-words={label ? undefined : ''} className="truncate text-[13px] font-semibold text-foreground">{label ? children : title}</span>
          {metaLine && <span data-not-words="" className="font-mono text-[10px] text-muted">{metaLine}</span>}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-1.5">
          {previewable &&
            (known || (proxy && viewer) ? (
              <Button
                variant="ghost"
                size="icon"
                className="size-8"
                aria-label={t('chat.media.preview')}
                onClick={known?.onLook ?? (() => viewer?.open({ url: href, name: meta?.name || label }))}
              >
                <Eye className="size-4" />
              </Button>
            ) : (
              <Button asChild variant="ghost" size="icon" className="size-8" aria-label={t('chat.media.preview')}>
                <a href={href} target="_blank" rel="noopener noreferrer">
                  <Eye className="size-4" />
                </a>
              </Button>
            ))}
          {given ? (
            <Button asChild variant="ghost" size="icon" className="size-8 text-mint-ink" aria-label={t('chat.media.download')}>
              <a
                href={mediaDownloadHref(href)}
                download
                onClick={(e) => {
                  if (e.defaultPrevented) return;
                  if (proxy && downloadAttachment && (!downloadAttachment.chatOnly || sessionId)
                      && downloadAttachment.start({ href, filename: meta?.name || label || t('chat.media.attachment'), size: meta?.size })) {
                    e.preventDefault();
                  } else {
                    handleMediaDownloadClick(e, href, meta?.name || label);
                  }
                }}
              >
                <Download className="size-4" />
              </a>
            </Button>
          ) : null}
        </span>
      </span>
      {inlineAudio && <audio controls preload="metadata" src={href} aria-label={title} className="h-9 w-full min-w-0" />}
    </span>
  );
};
