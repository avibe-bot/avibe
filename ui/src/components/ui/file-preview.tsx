import * as React from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronLeft, ChevronRight, Download, Loader2, Maximize2, ZoomIn, ZoomOut } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { Markdown } from '@/components/ui/markdown';
import { useTheme } from '@/context/ThemeContext';
import { apiFetch } from '@/lib/apiFetch';
import {
  EDITOR_FONT_DEFAULT,
  getEditorFontSize,
  subscribeEditorFontSize,
} from '@/lib/editorFontSize';
import {
  CODE_HIGHLIGHT_MAX_BYTES,
  CSV_MAX_COLS,
  CSV_MAX_ROWS,
  DOC_PREVIEW_MAX_BYTES,
  JSON_TREE_MAX_BYTES,
  JSON_TREE_MAX_NODES,
  PREVIEW_MAX_BYTES,
  codeLanguage,
  isSafeDocumentLink,
  previewRenderKind,
} from '@/lib/filePreview';
import { FIT_VIEW, type ImageView, clampPan, maxScale, oneToOneScale, toggleScale, zoomPercent, zoomToPoint } from '@/lib/imageZoom';
import {
  LARGE_MEDIA_THUMB_WIDTH,
  isBrowserConvertibleImage,
  toMediaPreviewUrl,
  toMediaThumbUrl,
} from '@/lib/mediaUrls';
import { shouldRenderPdfPages } from '@/lib/pdfPreview';
import { useLatestRef } from '@/lib/useLatestRef';

// ── Shared file-preview kernel ("Quick Look") ───────────────────────────────
// One read-only renderer for every previewable file, reused by the File Browser overlay, the editor's
// Source ⇄ Preview toggle, and the chat file viewer. A `source` is either a same-origin content `url`
// (fetched with apiFetch) or in-memory `text` (the editor's live, possibly-unsaved buffer). The kind
// is resolved from the name/mime (``previewRenderKind``), and every heavy engine — Shiki, the JSON
// tree, papaparse, and the Office parsers (docx-preview / SheetJS / PptxViewJS) — is dynamic-imported
// inside its own renderer, so none of them reach the apps/main bundle until that file type is opened.

export type PreviewSource = {
  name: string;
  mime?: string | null;
  /** Server-supplied extension (e.g. chat /meta `ext`) — used to classify when the name is just a
   *  descriptive label whose suffix doesn't match the real file type. */
  ext?: string | null;
  /** Same-origin, apiFetch-able content URL. Required for image / media / pdf / office; default fetch for text. */
  url?: string;
  /** In-memory text (the editor's live buffer). Used for text-derived kinds instead of fetching `url`. */
  text?: string;
  /** Known byte size, so an oversized text file is refused before being pulled into the page. */
  size?: number | null;
};

// JSON tree is the one renderer whose dep can't be dynamic-imported inline (it's a component), so it
// lives in its own module and loads lazily here.
const PreviewJson = React.lazy(() => import('@/components/ui/preview-json'));
// pdf.js and its worker, for the PDF reader used on phones and tablets (see PdfView).
const PdfPages = React.lazy(() => import('@/components/ui/pdf-pages'));

// ``onDownload`` — optional. When set, the image renderer's control cluster shows a download button
// that invokes it. Only a shell that does NOT already expose its own download affordance should pass
// it (today: the editor's preview tab); the chat modal, Files Preview window and mobile overlay carry
// download in their own chrome, so they leave this unset to avoid a duplicate control.
type FilePreviewProps = {
  source: PreviewSource;
  className?: string;
  onText?: (text: string) => void;
  onDownload?: () => void;
  /** Report content load outcome so a retained preview tab stays retryable until content loads. */
  onLoadState?: (loaded: boolean) => void;
};

function useReportLoadState(onLoadState: ((loaded: boolean) => void) | undefined, state: boolean | null) {
  const ref = useLatestRef(onLoadState);
  React.useEffect(() => {
    if (state !== null) ref.current?.(state);
  }, [ref, state]);
}

function areFilePreviewPropsEqual(prev: FilePreviewProps, next: FilePreviewProps): boolean {
  return (
    prev.className === next.className &&
    prev.onText === next.onText &&
    prev.onDownload === next.onDownload &&
    prev.source.name === next.source.name &&
    prev.source.mime === next.source.mime &&
    prev.source.ext === next.source.ext &&
    prev.source.url === next.source.url &&
    prev.source.text === next.source.text &&
    prev.source.size === next.source.size
  );
}

export const FilePreview: React.FC<FilePreviewProps> = React.memo(({
  source,
  className,
  onText,
  onDownload,
  onLoadState,
}) => {
  const { t } = useTranslation();
  const kind = React.useMemo(
    () => previewRenderKind(source.name, source.mime, source.ext),
    [source.name, source.mime, source.ext],
  );

  if (!kind) return <Centered className={className}>{t('preview.unsupported')}</Centered>;
  if (kind === 'image')
    return source.url ? <ImageBody src={source.url} name={source.name} mime={source.mime} ext={source.ext} className={className} onDownload={onDownload} onLoadState={onLoadState} /> : <Centered className={className}>{t('preview.failed')}</Centered>;
  if (kind === 'audio' || kind === 'video')
    return source.url ? <MediaView key={source.url} kind={kind} src={source.url} className={className} onLoadState={onLoadState} /> : <Centered className={className}>{t('preview.failed')}</Centered>;
  if (kind === 'pdf')
    return source.url ? <PdfView url={source.url} className={className} /> : <Centered className={className}>{t('preview.failed')}</Centered>;
  if (kind === 'docx' || kind === 'xlsx' || kind === 'pptx') {
    if (!source.url) return <Centered className={className}>{t('preview.failed')}</Centered>;
    // Office parsers pull the whole file into memory. The File Browser gates by `previewOverlayKind`'s
    // 25 MB cap, but the chat media proxy enforces no such limit — so refuse an oversized doc here
    // (when /meta gave a size) before fetching, rather than freezing the tab.
    if (source.size != null && source.size > DOC_PREVIEW_MAX_BYTES) return <Centered className={className}>{t('preview.tooLarge')}</Centered>;
    if (kind === 'docx') return <DocxView url={source.url} className={className} onLoadState={onLoadState} />;
    if (kind === 'xlsx') return <XlsxView url={source.url} className={className} onLoadState={onLoadState} />;
    return <PptxView url={source.url} className={className} onLoadState={onLoadState} />;
  }
  // svg / html / markdown / json / csv / code — all derived from the file's text.
  return (
    <TextPreview
      name={source.name}
      ext={source.ext}
      url={source.url}
      text={source.text}
      size={source.size}
      kind={kind}
      onText={onText}
      onLoadState={onLoadState}
      className={className}
    />
  );
}, areFilePreviewPropsEqual);
FilePreview.displayName = 'FilePreview';

// Shared loading / message chrome.
const Centered: React.FC<{ className?: string; children: React.ReactNode }> = React.memo(({ className, children }) => (
  <div className={clsx('grid h-full min-h-0 place-items-center bg-surface p-6 text-center text-[12.5px] text-muted', className)}>{children}</div>
));
Centered.displayName = 'Centered';

const Spinner: React.FC<{ className?: string }> = React.memo(({ className }) => (
  <Centered className={className}>
    <Loader2 className="size-5 animate-spin" />
  </Centered>
));
Spinner.displayName = 'Spinner';

// ── Image / SVG ──────────────────────────────────────────────────────────────
// Fit-to-container by default, with zoom/pan matching the chat lightbox's feel (image-viewer.tsx):
// wheel / trackpad zoom anchored at the cursor, pinch zoom + drag pan on touch, double-click / tap to
// toggle fit ⇄ 100% (actual pixels), and a floating control cluster (zoom out / percent / zoom in /
// reset — plus an optional download when the surrounding shell offers none of its own). The transform
// is hand-rolled (pure math in ``@/lib/imageZoom``) rather than pulling react-zoom-pan-pinch into the
// kernel: the kernel keeps every heavy engine out of the shared bundle, and a single <img>'s zoom does
// not warrant a dependency. Every shell that renders the kernel inherits this automatically. `src` is a
// content URL (raster) or a data: URL (SVG rendered from its text — an <img> neutralizes any SVG script).
const WHEEL_ZOOM_SENSITIVITY = 0.0015; // per normalized wheel-delta pixel; a ~100px notch is ~±16%
const BUTTON_ZOOM_STEP = 1.5; // ×/÷ per zoom-in / zoom-out button press
// Overlay buttons sit on the dark image mat, so the themed ghost foreground/hover (tuned for app
// surfaces) would vanish — override to white-on-translucent, compact, while keeping Button's focus /
// disabled / aria→title behavior. Mirrors image-viewer.tsx's OVERLAY_BTN.
const ZOOM_BTN = 'h-8 w-8 rounded-full text-white hover:bg-white/15 hover:text-white';

// Memoized image zoom toolbar so drag-panning (changing x/y at constant scale)
// never re-renders the 5 toolbar buttons and icons on every pointer move.
const ImageZoomToolbar: React.FC<{
  percent: number;
  atFit: boolean;
  atMax: boolean;
  hasDownload: boolean;
  onZoomOut: () => void;
  onZoomIn: () => void;
  onReset: () => void;
  onDownload: () => void;
}> = React.memo(({ percent, atFit, atMax, hasDownload, onZoomOut, onZoomIn, onReset, onDownload }) => {
  const { t } = useTranslation();
  return (
    <div className="pointer-events-none absolute inset-x-0 bottom-0 flex justify-center p-3" style={{ paddingBottom: 'max(0.75rem, env(safe-area-inset-bottom))' }}>
      <div className="pointer-events-auto flex items-center gap-0.5 rounded-full bg-black/55 px-1 py-1 text-white shadow-elevation-2 backdrop-blur-sm">
        <Button variant="ghost" size="icon" className={ZOOM_BTN} onClick={onZoomOut} disabled={atFit} aria-label={t('preview.zoomOut')}>
          <ZoomOut className="size-4" />
        </Button>
        <span className="min-w-[3.25rem] text-center text-[11px] font-medium tabular-nums" aria-live="polite">
          {percent}%
        </span>
        <Button variant="ghost" size="icon" className={ZOOM_BTN} onClick={onZoomIn} disabled={atMax} aria-label={t('preview.zoomIn')}>
          <ZoomIn className="size-4" />
        </Button>
        <span className="mx-0.5 h-4 w-px bg-white/20" aria-hidden />
        <Button variant="ghost" size="icon" className={ZOOM_BTN} onClick={onReset} disabled={atFit} aria-label={t('preview.resetZoom')}>
          <Maximize2 className="size-4" />
        </Button>
        {hasDownload && (
          <Button variant="ghost" size="icon" className={ZOOM_BTN} onClick={onDownload} aria-label={t('preview.download')}>
            <Download className="size-4" />
          </Button>
        )}
      </div>
    </div>
  );
});
ImageZoomToolbar.displayName = 'ImageZoomToolbar';

const ImageBody: React.FC<{
  src: string;
  name?: string;
  mime?: string | null;
  ext?: string | null;
  className?: string;
  onDownload?: () => void;
  onLoadState?: (loaded: boolean) => void;
}> = React.memo(({ src, name, mime, ext, className, onDownload, onLoadState }) => {
  const { t } = useTranslation();
  const fallbackSrc = React.useMemo(() => {
    if (!isBrowserConvertibleImage(name, mime, ext)) return null;
    const candidate = toMediaThumbUrl(src, LARGE_MEDIA_THUMB_WIDTH);
    return candidate !== src ? candidate : null;
  }, [src, name, mime, ext]);
  const [loadState, setLoadState] = React.useState<{
    src: string;
    fallback: boolean;
    status: 'loading' | 'ready' | 'error';
  }>(() => ({ src, fallback: false, status: 'loading' }));
  const currentLoad = loadState.src === src
    ? loadState
    : { src, fallback: false, status: 'loading' as const };
  const usingFallback = fallbackSrc !== null && currentLoad.fallback;
  const activeSrc = usingFallback ? fallbackSrc : src;
  const status = currentLoad.status;
  useReportLoadState(onLoadState, status === 'ready' ? true : status === 'error' ? false : null);
  const [view, setView] = React.useState<ImageView>(FIT_VIEW);
  // The 1:1 scale (natural ÷ fit): drives the percent readout, the double-click 100% target and the
  // max zoom. Measured on load and re-measured on resize, because the fit size tracks the container.
  const [oneToOne, setOneToOne] = React.useState(1);

  const statusRef = useLatestRef(status);
  const onDownloadRef = useLatestRef(onDownload);
  const stageRef = React.useRef<HTMLDivElement>(null);
  const imgRef = React.useRef<HTMLImageElement>(null);
  // Live touch/mouse pointers, tracked across moves so lifting one finger transitions cleanly from a
  // pinch back to a one-finger pan. ``pinch`` holds the previous two-finger distance/midpoint.
  const pointers = React.useRef(new Map<number, { x: number; y: number }>());
  const pinch = React.useRef<{ dist: number; midX: number; midY: number } | null>(null);

  React.useEffect(() => {
    // A cached image can finish before this effect (including StrictMode replay).
    // Do not overwrite its already-delivered load event with a permanent spinner.
    const image = imgRef.current;
    setLoadState((prev) => {
      const fallback = prev.src === src && prev.fallback;
      if (!image?.complete) return { src, fallback, status: 'loading' };
      if (image.naturalWidth > 0) return { src, fallback, status: 'ready' };
      if (fallbackSrc && !fallback) return { src, fallback: true, status: 'loading' };
      return { src, fallback, status: 'error' };
    });
    setView(FIT_VIEW);
  }, [activeSrc, src, fallbackSrc]);

  // Read geometry straight from the DOM on every gesture, so zoom/pan stays correct after the shell
  // (e.g. the Preview window) is resized with no stored size to go stale. ``offsetWidth/Height`` are
  // the untransformed fit-layout sizes — the CSS transform doesn't affect them. Coordinates returned
  // are the stage centre in client space (the anchor origin the zoom math expects).
  const measure = React.useCallback(() => {
    const stage = stageRef.current;
    const img = imgRef.current;
    if (!stage || !img) return null;
    const rect = stage.getBoundingClientRect();
    const one = oneToOneScale(img.naturalWidth, img.offsetWidth);
    return { cx: rect.left + rect.width / 2, cy: rect.top + rect.height / 2, cw: rect.width, ch: rect.height, fw: img.offsetWidth, fh: img.offsetHeight, one, max: maxScale(one) };
  }, []);

  // Native, non-passive wheel listener: React's synthetic onWheel is passive, so preventDefault (which
  // stops the shell/page from scrolling while we zoom) wouldn't take. Cursor-anchored.
  React.useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const m = measure();
      if (!m) return;
      // Normalize line / page delta modes to pixels so a mouse wheel and a trackpad feel consistent.
      const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? m.ch : 1;
      const factor = Math.exp(-e.deltaY * unit * WHEEL_ZOOM_SENSITIVITY);
      setView((v) => clampPan(zoomToPoint(v, v.scale * factor, e.clientX - m.cx, e.clientY - m.cy, m.max), m.fw, m.fh, m.cw, m.ch));
    };
    stage.addEventListener('wheel', onWheel, { passive: false });
    return () => stage.removeEventListener('wheel', onWheel);
  }, [measure]);

  // Re-clamp the pan (and refresh the 1:1 scale for the readout) when the stage resizes — a shrunk
  // window must not leave a zoomed image showing dead margin.
  React.useEffect(() => {
    const stage = stageRef.current;
    if (!stage || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => {
      const m = measure();
      if (!m) return;
      setOneToOne(m.one);
      setView((v) => clampPan(v, m.fw, m.fh, m.cw, m.ch));
    });
    ro.observe(stage);
    return () => ro.disconnect();
  }, [measure]);

  const onPointerDown = React.useCallback((e: React.PointerEvent) => {
    if (statusRef.current !== 'ready') return;
    stageRef.current?.setPointerCapture(e.pointerId);
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()];
      pinch.current = { dist: Math.hypot(a.x - b.x, a.y - b.y), midX: (a.x + b.x) / 2, midY: (a.y + b.y) / 2 };
    }
  }, [statusRef]);

  const onPointerMove = React.useCallback((e: React.PointerEvent) => {
    const prev = pointers.current.get(e.pointerId);
    if (!prev) return;
    const cur = { x: e.clientX, y: e.clientY };
    pointers.current.set(e.pointerId, cur);
    const m = measure();
    if (!m) return;
    if (pointers.current.size >= 2 && pinch.current) {
      // Pinch: scale by the change in finger distance (anchored at the midpoint) AND pan by the
      // midpoint's own movement, so two fingers zoom and drag at once.
      const [a, b] = [...pointers.current.values()];
      const dist = Math.hypot(a.x - b.x, a.y - b.y);
      const midX = (a.x + b.x) / 2;
      const midY = (a.y + b.y) / 2;
      const ratio = pinch.current.dist > 0 ? dist / pinch.current.dist : 1;
      const dx = midX - pinch.current.midX;
      const dy = midY - pinch.current.midY;
      pinch.current = { dist, midX, midY };
      setView((v) => {
        const zoomed = zoomToPoint(v, v.scale * ratio, midX - m.cx, midY - m.cy, m.max);
        return clampPan({ scale: zoomed.scale, x: zoomed.x + dx, y: zoomed.y + dy }, m.fw, m.fh, m.cw, m.ch);
      });
    } else if (pointers.current.size === 1) {
      // Drag pan — only meaningful once zoomed in (clampPan pins a fit-sized image centred anyway).
      const dx = cur.x - prev.x;
      const dy = cur.y - prev.y;
      setView((v) => (v.scale > 1 ? clampPan({ scale: v.scale, x: v.x + dx, y: v.y + dy }, m.fw, m.fh, m.cw, m.ch) : v));
    }
  }, [measure]);

  const endPointer = React.useCallback((e: React.PointerEvent) => {
    pointers.current.delete(e.pointerId);
    if (pointers.current.size < 2) pinch.current = null;
  }, []);

  const onDoubleClick = React.useCallback((e: React.MouseEvent) => {
    if (statusRef.current !== 'ready') return;
    const m = measure();
    if (!m) return;
    setView((v) => clampPan(zoomToPoint(v, toggleScale(v.scale, m.one, m.max), e.clientX - m.cx, e.clientY - m.cy, m.max), m.fw, m.fh, m.cw, m.ch));
  }, [measure, statusRef]);

  // Buttons zoom about the stage centre (anchor 0,0 in centre-relative coords).
  const zoomByButton = React.useCallback((dir: 1 | -1) => {
    const m = measure();
    if (!m) return;
    setView((v) => clampPan(zoomToPoint(v, dir > 0 ? v.scale * BUTTON_ZOOM_STEP : v.scale / BUTTON_ZOOM_STEP, 0, 0, m.max), m.fw, m.fh, m.cw, m.ch));
  }, [measure]);

  const handleZoomOut = React.useCallback(() => zoomByButton(-1), [zoomByButton]);
  const handleZoomIn = React.useCallback(() => zoomByButton(1), [zoomByButton]);
  const handleReset = React.useCallback(() => setView(FIT_VIEW), []);
  const handleDownload = React.useCallback(() => { onDownloadRef.current?.(); }, [onDownloadRef]);
  const handleLoad = React.useCallback(() => {
    setLoadState((prev) => ({ src, fallback: prev.src === src && prev.fallback, status: 'ready' }));
    const m = measure();
    if (m) setOneToOne(m.one);
  }, [measure, src]);
  const handleError = React.useCallback(() => {
    setLoadState((prev) => {
      const fallback = prev.src === src && prev.fallback;
      if (fallbackSrc && !fallback) {
        return { src, fallback: true, status: 'loading' };
      }
      return { src, fallback, status: 'error' };
    });
  }, [fallbackSrc, src]);

  if (status === 'error') return <Centered className={clsx('!bg-[#0c0c0f]', className)}>{t('preview.failed')}</Centered>;

  const atFit = view.scale <= 1.001;
  const atMax = view.scale >= maxScale(oneToOne) - 0.001;
  const percent = zoomPercent(view.scale, oneToOne);

  return (
    <div className={clsx('relative h-full min-h-0 overflow-hidden bg-[#0c0c0f]', className)}>
      <div
        ref={stageRef}
        className="absolute inset-0 touch-none select-none overflow-hidden"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endPointer}
        onPointerCancel={endPointer}
        onDoubleClick={onDoubleClick}
      >
        {status === 'loading' && <div className="absolute inset-0 grid place-items-center text-[12px] text-muted">{t('common.loading')}</div>}
        <img
          key={activeSrc}
          ref={imgRef}
          src={activeSrc}
          alt={name || ''}
          onLoad={handleLoad}
          onError={handleError}
          draggable={false}
          style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }}
          className={clsx(
            'absolute inset-0 m-auto max-h-full max-w-full object-contain',
            status !== 'ready' && 'opacity-0',
            view.scale > 1 ? 'cursor-grab active:cursor-grabbing' : 'cursor-zoom-in',
          )}
        />
      </div>
      {status === 'ready' && (
        // Control cluster — a sibling of the gesture stage so its own clicks/wheel never feed the
        // pan/zoom handlers. The strip is transparent to pointer events except the pill; the bottom
        // safe-area inset keeps it clear of the mobile home indicator inside the full-screen overlay.
        <ImageZoomToolbar
          percent={percent}
          atFit={atFit}
          atMax={atMax}
          hasDownload={Boolean(onDownload)}
          onZoomOut={handleZoomOut}
          onZoomIn={handleZoomIn}
          onReset={handleReset}
          onDownload={handleDownload}
        />
      )}
    </div>
  );
});
ImageBody.displayName = 'ImageBody';

// ── PDF ───────────────────────────────────────────────────────────────────────
// The browser's built-in viewer via an <iframe> where it is a real reader (desktop browsers and the
// desktop shells): the backend serves PDF inline (same-origin), so it frames without CSP trouble and
// brings search, selection and printing. Phones and tablets get our own page renderer instead
// (``shouldRenderPdfPages``): iOS paints only a framed PDF's first page and Android frames nothing.
const PdfView: React.FC<{ url: string; className?: string }> = React.memo(({ url, className }) => {
  const { t } = useTranslation();
  const [renderPages] = React.useState(() => shouldRenderPdfPages());
  if (renderPages) {
    return (
      <React.Suspense fallback={<Spinner className={clsx('!bg-[#0c0c0f]', className)} />}>
        <PdfPages key={url} url={url} className={className} />
      </React.Suspense>
    );
  }
  return <iframe title={t('preview.title')} src={url} className={clsx('h-full w-full border-0 bg-white', className)} />;
});
PdfView.displayName = 'PdfView';

// ── Audio / Video ────────────────────────────────────────────────────────────
// Native players pointed straight at the same-origin content URL (like <img> and the PDF iframe), so
// the session cookie authenticates and the browser streams with Range requests instead of buffering
// the whole file into a blob. Chat-media videos try the faststart lightweight ``/preview`` endpoint
// first and automatically fall back once to the original ``src`` on error before showing the shared
// failure message (keyed by ``src`` at the call site, so a new file starts unfailed).
const MediaView: React.FC<{ kind: 'audio' | 'video'; src: string; className?: string; onLoadState?: (loaded: boolean) => void }> = React.memo(({ kind, src, className, onLoadState }) => {
  const { t } = useTranslation();
  const previewSrc = React.useMemo(
    () => (kind === 'video' ? toMediaPreviewUrl(src) : src),
    [kind, src],
  );
  const mediaKey = `${kind}:${src}`;
  const [failedPreviewKey, setFailedPreviewKey] = React.useState<string | null>(null);
  const [failedOriginalKey, setFailedOriginalKey] = React.useState<string | null>(null);
  const [loadedKey, setLoadedKey] = React.useState<string | null>(null);
  const useOriginal = failedPreviewKey === mediaKey;
  const failed = failedOriginalKey === mediaKey;
  const activeSrc = useOriginal ? src : previewSrc;
  useReportLoadState(onLoadState, failed ? false : loadedKey === mediaKey ? true : null);
  const handleLoaded = React.useCallback(() => setLoadedKey(mediaKey), [mediaKey]);
  const handleError = React.useCallback(() => {
    if (!useOriginal && previewSrc !== src) {
      setFailedPreviewKey(mediaKey);
      return;
    }
    setFailedOriginalKey(mediaKey);
  }, [useOriginal, previewSrc, src, mediaKey]);
  if (failed) return <Centered className={className}>{t('preview.failed')}</Centered>;
  if (kind === 'audio')
    return (
      <Centered className={className}>
        <audio controls preload="metadata" src={src} onLoadedMetadata={handleLoaded} onError={handleError} className="w-full max-w-md" />
      </Centered>
    );
  return (
    <div className={clsx('grid h-full min-h-0 place-items-center bg-black', className)}>
      <video controls playsInline preload="metadata" src={activeSrc} onLoadedMetadata={handleLoaded} onError={handleError} className="max-h-full max-w-full" />
    </div>
  );
});
MediaView.displayName = 'MediaView';

// ── HTML ──────────────────────────────────────────────────────────────────────
// Render the markup in a fully sandboxed iframe: `sandbox=""` disables scripts, same-origin access,
// forms, and popups. But sandbox does NOT stop subresource fetches — a `<img src="https://…">` or CSS
// import in an untrusted file would still hit the network and leak the viewer's IP on preview. So we
// prepend a restrictive CSP <meta> (parsed before any subresource): network pinned to nothing, only
// inline styles + data: URIs allowed. Relative/remote asset references won't resolve — acceptable for
// a static, no-network preview (mirrors the no-auto-fetch policy of chat Markdown previews).
const HTML_PREVIEW_CSP =
  "default-src 'none'; img-src data:; media-src data:; font-src data:; style-src 'unsafe-inline' data:; base-uri 'none'; form-action 'none'";

// Build the srcDoc for an HTML preview. Parse via a <template>, NOT DOMParser: a template's contents
// live in a browsing-context-less "template contents owner" document, so they're truly inert — no
// <img>/<iframe> subresource is fetched while we inspect them (MDN warns a DOMParser document *can*
// download those). Parsing (vs. a regex) still decodes entities, so an obfuscated
// `http-equiv="ref&#114;esh"` normalizes to `refresh` and is dropped. We then prepend our restrictive
// CSP (parsed before any subresource in the eventual iframe) — so the actual rendering frame fetches
// nothing and can't auto-navigate.
function buildHtmlPreviewDoc(html: string): string {
  const tpl = document.createElement('template');
  tpl.innerHTML = html; // inert: template contents never load resources
  tpl.content.querySelectorAll('meta[http-equiv]').forEach((m) => {
    if ((m.getAttribute('http-equiv') || '').trim().toLowerCase() === 'refresh') m.remove();
  });
  // The <template> innerHTML getter serializes the (now meta-refresh-free) contents.
  return `<!DOCTYPE html><meta http-equiv="Content-Security-Policy" content="${HTML_PREVIEW_CSP}">\n${tpl.innerHTML}`;
}

const HtmlView: React.FC<{ html: string; className?: string }> = React.memo(({ html, className }) => {
  const { t } = useTranslation();
  const safeHtml = React.useMemo(() => buildHtmlPreviewDoc(html), [html]);
  return (
    <iframe
      title={t('preview.title')}
      sandbox=""
      referrerPolicy="no-referrer"
      srcDoc={safeHtml}
      className={clsx('h-full w-full border-0 bg-white', className)}
    />
  );
});
HtmlView.displayName = 'HtmlView';

// ── Office (docx / xlsx / pptx) ────────────────────────────────────────────────
// Neutralize hyperlinks in rendered-into-the-DOM content (docx-preview copies a DOCX relationship
// target straight into <a href>, so a crafted `javascript:` link would run in the app origin on
// click). Anything that isn't a plain web/mail link has its href stripped (inert text); safe links
// open in a new tab so a click can't navigate the workbench away.
function sanitizeRenderedLinks(root: HTMLElement) {
  root.querySelectorAll('a[href]').forEach((a) => {
    if (isSafeDocumentLink(a.getAttribute('href') || '', window.location.href)) {
      a.setAttribute('target', '_blank');
      a.setAttribute('rel', 'noopener noreferrer');
    } else {
      a.removeAttribute('href');
    }
  });
}

// Fetch the file bytes once per URL. Shared by the Office views; their parsers want an ArrayBuffer.
function useFileBytes(url: string) {
  const [state, setState] = React.useState<{ status: 'loading' | 'ready' | 'error' | 'toolarge'; bytes: ArrayBuffer | null }>({ status: 'loading', bytes: null });
  React.useEffect(() => {
    let alive = true;
    setState({ status: 'loading', bytes: null });
    (async () => {
      try {
        const res = await apiFetch(url, { headers: { Accept: '*/*' } });
        if (!res.ok) throw new Error(`http ${res.status}`);
        // The dispatch checks the /meta size, but that can be stale (the media token serves a mutable
        // path). Re-check the actual response: refuse by Content-Length before reading, then guard the
        // final byte length too — mirroring the text preview's size checks.
        const len = Number(res.headers.get('content-length'));
        if (Number.isFinite(len) && len > DOC_PREVIEW_MAX_BYTES) {
          if (alive) setState({ status: 'toolarge', bytes: null });
          return;
        }
        const bytes = await res.arrayBuffer();
        if (bytes.byteLength > DOC_PREVIEW_MAX_BYTES) {
          if (alive) setState({ status: 'toolarge', bytes: null });
          return;
        }
        if (alive) setState({ status: 'ready', bytes });
      } catch {
        if (alive) setState({ status: 'error', bytes: null });
      }
    })();
    return () => {
      alive = false;
    };
  }, [url]);
  return state;
}

// DOCX → docx-preview renders the document into a scrollable container (white pages on a neutral mat).
const DocxView: React.FC<{ url: string; className?: string; onLoadState?: (loaded: boolean) => void }> = React.memo(({ url, className, onLoadState }) => {
  const { t } = useTranslation();
  const ref = React.useRef<HTMLDivElement>(null);
  const { status, bytes } = useFileBytes(url);
  const [render, setRender] = React.useState<'idle' | 'done' | 'error'>('idle');
  useReportLoadState(onLoadState, status === 'error' || render === 'error' ? false : render === 'done' ? true : null);

  React.useEffect(() => {
    if (status !== 'ready' || !bytes || !ref.current) return;
    let alive = true;
    const container = ref.current;
    setRender('idle');
    (async () => {
      try {
        const { renderAsync } = await import('docx-preview');
        if (!alive) return;
        container.innerHTML = '';
        // renderAltChunks: false — a DOCX can embed an HTML "altChunk" part, which docx-preview would
        // otherwise render straight into our DOM (with remote subresources / active attributes),
        // bypassing the sandbox+CSP path used for .html previews. Disable it for untrusted files.
        await renderAsync(bytes, container, undefined, { className: 'docx-rendered', inWrapper: true, ignoreLastRenderedPageBreak: true, renderAltChunks: false });
        if (alive) {
          sanitizeRenderedLinks(container); // strip javascript:/unsafe DOCX hyperlinks before the user can click
          setRender('done');
        }
      } catch {
        if (alive) setRender('error');
      }
    })();
    return () => {
      alive = false;
    };
  }, [status, bytes]);

  if (status === 'toolarge') return <Centered className={className}>{t('preview.tooLarge')}</Centered>;
  if (status === 'error' || render === 'error') return <Centered className={className}>{t('preview.failed')}</Centered>;
  return (
    <div className={clsx('relative h-full min-h-0 overflow-auto bg-neutral-200 p-4', className)}>
      {(status === 'loading' || render === 'idle') && (
        <div className="absolute inset-0 grid place-items-center text-[12px] text-muted">
          <Loader2 className="size-5 animate-spin" />
        </div>
      )}
      <div ref={ref} className="mx-auto" />
    </div>
  );
});
DocxView.displayName = 'DocxView';

// XLSX → SheetJS parses to plain values, then each VISIBLE sheet renders as a React <table> — NOT
// dangerouslySetInnerHTML. sheet_to_html injects a cell's `.h` (rich-text HTML) raw, so a crafted
// workbook could smuggle active markup (e.g. a javascript: link) into the app DOM; rendering parsed
// values through React escapes everything and removes that XSS surface. Hidden / very-hidden sheets
// are dropped (Excel keeps them out of view too). The range is clamped (rows × cols) so a huge sheet
// can't freeze the tab by mounting hundreds of thousands of cells.
type XlsxSheet = { name: string; rows: string[][]; cols: number; truncated: boolean };

const XlsxSheetTable: React.FC<{ sheet: XlsxSheet | undefined }> = React.memo(({ sheet }) => {
  const colIdx = React.useMemo(
    () => Array.from({ length: sheet?.cols ?? 0 }, (_, i) => i),
    [sheet?.cols],
  );
  const rows = sheet?.rows;
  return (
    <div className="vr-fileview-csv min-h-0 flex-1 overflow-auto p-2">
      <table className="vr-fileview-table">
        <tbody>
          {(rows ?? []).map((r, ri) => (
            <tr key={ri}>{colIdx.map((ci) => <td key={ci}>{r[ci] ?? ''}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
});
XlsxSheetTable.displayName = 'XlsxSheetTable';

const XlsxSheetTabs: React.FC<{
  sheets: XlsxSheet[];
  active: number;
  onSelect: (index: number) => void;
}> = React.memo(({ sheets, active, onSelect }) => (
  <div className="flex shrink-0 items-center gap-1 overflow-x-auto border-t border-border bg-surface-2 px-2 py-1">
    {sheets.map((s, i) => (
      <button
        key={s.name + i}
        type="button"
        onClick={() => onSelect(i)}
        className={clsx(
          'shrink-0 rounded px-2 py-0.5 text-[11.5px] transition',
          i === active ? 'bg-cyan-soft text-foreground' : 'text-muted hover:bg-wash hover:text-foreground',
        )}
      >
        {s.name}
      </button>
    ))}
  </div>
));
XlsxSheetTabs.displayName = 'XlsxSheetTabs';

const XlsxView: React.FC<{ url: string; className?: string; onLoadState?: (loaded: boolean) => void }> = React.memo(({ url, className, onLoadState }) => {
  const { t } = useTranslation();
  const { status, bytes } = useFileBytes(url);
  const [sheets, setSheets] = React.useState<XlsxSheet[] | null>(null);
  const [active, setActive] = React.useState(0);
  const [failed, setFailed] = React.useState(false);
  useReportLoadState(onLoadState, status === 'error' || failed ? false : status === 'ready' && sheets !== null ? true : null);

  React.useEffect(() => {
    if (status !== 'ready' || !bytes) return;
    let alive = true;
    setSheets(null);
    setActive(0);
    setFailed(false);
    (async () => {
      try {
        const XLSX = await import('xlsx');
        if (!alive) return;
        const wb = XLSX.read(bytes, { type: 'array' });
        const MAX_ROWS = 1000;
        const MAX_COLS = 60;
        const out: XlsxSheet[] = [];
        wb.SheetNames.forEach((name, i) => {
          if (wb.Workbook?.Sheets?.[i]?.Hidden) return; // 1 = hidden, 2 = very hidden → skip
          const ws = wb.Sheets[name];
          // Clamp the declared range BEFORE converting: sheet_to_json materializes the whole `!ref`
          // grid, and with blankrows/defval a small workbook with a huge sparse `!ref` would allocate
          // hundreds of thousands of empty rows and freeze the tab. Trim `!ref` so the cap applies
          // before allocation.
          let truncated = false;
          if (ws['!ref']) {
            const r = XLSX.utils.decode_range(ws['!ref']);
            if (r.e.r - r.s.r > MAX_ROWS) {
              r.e.r = r.s.r + MAX_ROWS;
              truncated = true;
            }
            if (r.e.c - r.s.c > MAX_COLS) {
              r.e.c = r.s.c + MAX_COLS;
              truncated = true;
            }
            ws['!ref'] = XLSX.utils.encode_range(r);
          }
          const rows = XLSX.utils.sheet_to_json(ws, { header: 1, raw: false, defval: '', blankrows: true }) as unknown as string[][];
          const cols = rows.reduce((m, r) => Math.max(m, r.length), 0);
          out.push({ name, rows, cols, truncated });
        });
        if (alive) setSheets(out);
      } catch {
        if (alive) setFailed(true);
      }
    })();
    return () => {
      alive = false;
    };
  }, [status, bytes]);

  if (status === 'toolarge') return <Centered className={className}>{t('preview.tooLarge')}</Centered>;
  if (status === 'error' || failed) return <Centered className={className}>{t('preview.failed')}</Centered>;
  if (!sheets) return <Spinner className={className} />;
  if (sheets.length === 0) return <Centered className={className}>{t('preview.empty')}</Centered>;
  const sheet = sheets[active];

  return (
    <div className={clsx('flex h-full min-h-0 flex-col bg-surface', className)}>
      {sheet?.truncated && (
        <div className="shrink-0 border-b border-amber-300 bg-amber-50 px-3 py-1 text-[11.5px] text-amber-800">{t('preview.truncated')}</div>
      )}
      <XlsxSheetTable sheet={sheet} />
      {sheets.length > 1 && <XlsxSheetTabs sheets={sheets} active={active} onSelect={setActive} />}
    </div>
  );
});
XlsxView.displayName = 'XlsxView';

const PptxSlideControls: React.FC<{
  index: number;
  count: number;
  onPrev: () => void;
  onNext: () => void;
}> = React.memo(({ index, count, onPrev, onNext }) => (
  <div className="flex shrink-0 items-center justify-center gap-3 border-t border-border bg-surface-2 px-2 py-1.5 text-[12px] text-muted">
    <button type="button" disabled={index <= 0} onClick={onPrev} className="grid size-6 place-items-center rounded transition hover:bg-foreground/10 hover:text-foreground disabled:opacity-30">
      <ChevronLeft className="size-4" />
    </button>
    <span className="tabular-nums">
      {index + 1} / {count}
    </span>
    <button type="button" disabled={index >= count - 1} onClick={onNext} className="grid size-6 place-items-center rounded transition hover:bg-foreground/10 hover:text-foreground disabled:opacity-30">
      <ChevronRight className="size-4" />
    </button>
  </div>
));
PptxSlideControls.displayName = 'PptxSlideControls';

// PPTX → PptxViewJS renders one slide to a canvas; a control bar pages through. Canvas (not HTML), so
// text isn't selectable, but it's read-only browsing.
const PptxView: React.FC<{ url: string; className?: string; onLoadState?: (loaded: boolean) => void }> = React.memo(({ url, className, onLoadState }) => {
  const { t } = useTranslation();
  const canvasRef = React.useRef<HTMLCanvasElement>(null);
  const viewerRef = React.useRef<{ goToSlide: (i: number, c?: HTMLCanvasElement | null) => Promise<unknown>; destroy: () => void } | null>(null);
  const { status, bytes } = useFileBytes(url);
  const [count, setCount] = React.useState(0);
  const [index, setIndex] = React.useState(0);
  const [failed, setFailed] = React.useState(false);
  useReportLoadState(onLoadState, status === 'error' || failed ? false : status === 'ready' && count > 0 ? true : null);

  React.useEffect(() => {
    if (status !== 'ready' || !bytes || !canvasRef.current) return;
    let alive = true;
    setFailed(false);
    setCount(0);
    setIndex(0);
    (async () => {
      try {
        const { PPTXViewer } = await import('pptxviewjs');
        if (!alive || !canvasRef.current) return;
        const viewer = new PPTXViewer({ canvas: canvasRef.current, slideSizeMode: 'fit' });
        await viewer.loadFile(bytes);
        if (!alive) {
          viewer.destroy();
          return;
        }
        viewerRef.current = viewer;
        setCount(viewer.getSlideCount());
        await viewer.render(canvasRef.current); // canonical first paint (renders the current slide, 0)
      } catch {
        if (alive) setFailed(true);
      }
    })();
    return () => {
      alive = false;
      viewerRef.current?.destroy();
      viewerRef.current = null;
    };
  }, [status, bytes]);

  const go = React.useCallback((next: number) => {
    if (!viewerRef.current || next < 0 || next >= count) return;
    setIndex(next);
    void viewerRef.current.goToSlide(next, canvasRef.current);
  }, [count]);
  const indexRef = useLatestRef(index);
  const goPrev = React.useCallback(() => go(indexRef.current - 1), [go, indexRef]);
  const goNext = React.useCallback(() => go(indexRef.current + 1), [go, indexRef]);

  if (status === 'toolarge') return <Centered className={className}>{t('preview.tooLarge')}</Centered>;
  if (status === 'error' || failed) return <Centered className={className}>{t('preview.failed')}</Centered>;
  return (
    <div className={clsx('flex h-full min-h-0 flex-col bg-[#0c0c0f]', className)}>
      <div className="grid min-h-0 flex-1 place-items-center overflow-auto p-4">
        {status === 'loading' && (
          <div className="col-start-1 row-start-1 text-[12px] text-muted">
            <Loader2 className="size-5 animate-spin" />
          </div>
        )}
        <canvas ref={canvasRef} className="col-start-1 row-start-1 max-h-full max-w-full" />
      </div>
      {count > 1 && <PptxSlideControls index={index} count={count} onPrev={goPrev} onNext={goNext} />}
    </div>
  );
});
PptxView.displayName = 'PptxView';

// ── Text-derived kinds (svg / html / markdown / json / csv / code) ─────────────
type TextKind = 'svg' | 'html' | 'markdown' | 'json' | 'csv' | 'code';

const MarkdownBody: React.FC<{ text: string }> = React.memo(({ text }) => (
  <div className="h-full min-h-0 overflow-auto bg-surface">
    <Markdown content={text} interactive={false} className="vr-fileview-md mx-auto max-w-3xl px-6 py-5" />
  </div>
));
MarkdownBody.displayName = 'MarkdownBody';

const SvgImageBody: React.FC<{ text: string; name: string }> = React.memo(({ text, name }) => {
  const dataUrl = React.useMemo(
    () => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(text)}`,
    [text],
  );
  return <ImageBody src={dataUrl} name={name} />;
});
SvgImageBody.displayName = 'SvgImageBody';

const TextPreview: React.FC<{
  name: string;
  ext?: string | null;
  url?: string;
  text?: string;
  size?: number | null;
  kind: TextKind;
  onText?: (text: string) => void;
  onLoadState?: (loaded: boolean) => void;
  className?: string;
}> = React.memo(({ name, ext, url, text: initialText, size, kind, onText, onLoadState, className }) => {
  const { t } = useTranslation();
  const onTextRef = useLatestRef(onText);
  const fontSize = React.useSyncExternalStore(
    subscribeEditorFontSize,
    getEditorFontSize,
    () => EDITOR_FONT_DEFAULT,
  );
  const [state, setState] = React.useState<{ phase: 'loading' | 'ready' | 'error' | 'toolarge'; text: string }>(() =>
    initialText != null ? { phase: 'ready', text: initialText } : { phase: 'loading', text: '' },
  );
  useReportLoadState(onLoadState, state.phase === 'ready' ? true : state.phase === 'error' ? false : null);

  React.useEffect(() => {
    if (initialText != null) {
      setState({ phase: 'ready', text: initialText });
      onTextRef.current?.(initialText);
      return;
    }
    if (!url) {
      setState({ phase: 'error', text: '' });
      return;
    }
    let alive = true;
    setState({ phase: 'loading', text: '' });
    (async () => {
      try {
        if (size != null && size > PREVIEW_MAX_BYTES) {
          if (alive) setState({ phase: 'toolarge', text: '' });
          return;
        }
        const res = await apiFetch(url, { headers: { Accept: '*/*' } });
        if (!alive) return;
        if (!res.ok) {
          setState({ phase: 'error', text: '' });
          return;
        }
        // Refuse a huge body by Content-Length before reading it in, then a final guard for the
        // (rare) chunked / no-Content-Length case.
        const len = Number(res.headers.get('content-length'));
        if (Number.isFinite(len) && len > PREVIEW_MAX_BYTES) {
          setState({ phase: 'toolarge', text: '' });
          return;
        }
        const fetched = await res.text();
        if (!alive) return;
        if (fetched.length > PREVIEW_MAX_BYTES) {
          setState({ phase: 'toolarge', text: '' });
          return;
        }
        setState({ phase: 'ready', text: fetched });
        onTextRef.current?.(fetched);
      } catch {
        if (alive) setState({ phase: 'error', text: '' });
      }
    })();
    return () => {
      alive = false;
    };
  }, [url, initialText, size, onTextRef]);

  const lang = React.useMemo(() => codeLanguage(name, ext), [name, ext]);
  const textStyle = React.useMemo(
    () => ({ '--vr-fileview-font-size': `${fontSize}px` }) as React.CSSProperties,
    [fontSize],
  );

  if (state.phase === 'loading') return <Spinner className={className} />;
  if (state.phase === 'toolarge') return <Centered className={className}>{t('preview.tooLarge')}</Centered>;
  if (state.phase === 'error') return <Centered className={className}>{t('preview.failed')}</Centered>;

  const text = state.text;
  let content: React.ReactNode;
  if (kind === 'markdown') {
    content = <MarkdownBody text={text} />;
  } else if (kind === 'svg') {
    content = <SvgImageBody text={text} name={name} />;
  } else if (kind === 'html') {
    content = <HtmlView html={text} />;
  } else if (kind === 'json') {
    content = <JsonBlock text={text} />;
  } else if (kind === 'csv') {
    content = <CsvTable text={text} />;
  } else {
    content = <CodeBlock code={text} lang={lang} />;
  }

  return (
    <div
      className={clsx('vr-fileview-text h-full min-h-0', className)}
      style={textStyle}
    >
      {content}
    </div>
  );
});
TextPreview.displayName = 'TextPreview';

// Scroll container shared by the text renderers (their inner markup owns its own padding via the
// .vr-fileview-* rules, so this only provides the sized, scrollable box).
const TextScroll: React.FC<{ className?: string; children: React.ReactNode }> = React.memo(({ className, children }) => (
  <div className={clsx('vr-fileview-body h-full min-h-0 overflow-auto bg-surface', className)}>{children}</div>
));
TextScroll.displayName = 'TextScroll';

// Code / source: highlight asynchronously (Shiki + grammar, both dynamic-imported), falling back to
// plain escaped text while pending, when the file is too big to tokenize, or if highlighting fails.
const CodeBlock: React.FC<{ code: string; lang: string; className?: string }> = React.memo(({ code, lang, className }) => {
  const { resolvedTheme } = useTheme();
  const [html, setHtml] = React.useState<string | null>(null);
  React.useEffect(() => {
    if (code.length > CODE_HIGHLIGHT_MAX_BYTES) return; // too big — keep the plain <pre> fallback
    let alive = true;
    setHtml(null);
    import('@/lib/highlighter')
      .then(({ highlightCode }) => highlightCode(code, lang, resolvedTheme === 'light' ? 'github-light' : 'github-dark'))
      .then((out) => alive && setHtml(out))
      .catch(() => alive && setHtml(null));
    return () => {
      alive = false;
    };
  }, [code, lang, resolvedTheme]);
  // Shiki escapes the code text, so the HTML is safe to inject.
  if (html) return <TextScroll className={className}><div className="vr-fileview-code" dangerouslySetInnerHTML={{ __html: html }} /></TextScroll>;
  return (
    <TextScroll className={className}>
      <pre className="vr-fileview-pre">{code}</pre>
    </TextScroll>
  );
});
CodeBlock.displayName = 'CodeBlock';

const CsvTableGrid: React.FC<{
  head: string[];
  bodyRows: string[][];
  shownCols: number;
}> = React.memo(({ head, bodyRows, shownCols }) => {
  const colIdx = React.useMemo(
    () => Array.from({ length: shownCols }, (_, i) => i),
    [shownCols],
  );
  return (
    <div className="vr-fileview-csv">
      <table className="vr-fileview-table">
        <thead>
          <tr>{colIdx.map((ci) => <th key={ci}>{head[ci] ?? ''}</th>)}</tr>
        </thead>
        <tbody>
          {bodyRows.map((r, ri) => (
            <tr key={ri}>{colIdx.map((ci) => <td key={ci}>{r[ci] ?? ''}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
});
CsvTableGrid.displayName = 'CsvTableGrid';

const CsvTable: React.FC<{ text: string; className?: string }> = React.memo(({ text, className }) => {
  const { t } = useTranslation();
  const [parsed, setParsed] = React.useState<{ rows: string[][]; more: boolean; cols: number } | null>(null);
  React.useEffect(() => {
    let alive = true;
    setParsed(null);
    (async () => {
      try {
        const Papa = (await import('papaparse')).default;
        if (!alive) return;
        // Don't trim: leading whitespace / an empty first cell is data. ``preview`` stops Papa after
        // the rows we show (+1 to detect "there's more"), so a giant file isn't fully materialized.
        const out = Papa.parse<string[]>(text, { skipEmptyLines: true, preview: CSV_MAX_ROWS + 1 });
        const all = (out.data || []) as string[][];
        const shown = all.slice(0, CSV_MAX_ROWS);
        const cols = shown.reduce((max, r) => Math.max(max, r.length), 0); // widest row, not the first
        if (alive) setParsed({ rows: shown, more: all.length > CSV_MAX_ROWS, cols });
      } catch {
        if (alive) setParsed({ rows: [], more: false, cols: 0 });
      }
    })();
    return () => {
      alive = false;
    };
  }, [text]);

  const tableParts = React.useMemo(() => {
    if (!parsed || parsed.rows.length === 0 || parsed.cols === 0) return null;
    const [head, ...bodyRows] = parsed.rows;
    const shownCols = Math.min(parsed.cols, CSV_MAX_COLS);
    return { head, bodyRows, shownCols, colsTruncated: parsed.cols > shownCols };
  }, [parsed]);

  if (!parsed) return <Spinner className={className} />;
  if (!tableParts)
    return (
      <TextScroll className={className}>
        <pre className="vr-fileview-pre">{text}</pre>
      </TextScroll>
    );
  const { head, bodyRows, shownCols, colsTruncated } = tableParts;
  const { rows, more, cols } = parsed;
  return (
    <TextScroll className={className}>
      <CsvTableGrid head={head} bodyRows={bodyRows} shownCols={shownCols} />
      {(more || colsTruncated) && (
        <div className="vr-fileview-note">
          {[more ? t('preview.csvTruncated', { count: rows.length }) : null, colsTruncated ? t('preview.csvColsTruncated', { shown: shownCols, total: cols }) : null]
            .filter(Boolean)
            .join(' · ')}
        </div>
      )}
    </TextScroll>
  );
});
CsvTable.displayName = 'CsvTable';

// Count nodes in a parsed JSON value, short-circuiting past the limit. Iterative to avoid deep recursion.
function jsonNodeCount(root: unknown, limit: number): number {
  let count = 0;
  const stack: unknown[] = [root];
  while (stack.length > 0) {
    const v = stack.pop();
    count += 1;
    if (count > limit) return count;
    if (v !== null && typeof v === 'object') {
      const children = Array.isArray(v) ? v : Object.values(v as Record<string, unknown>);
      for (let i = 0; i < children.length; i += 1) stack.push(children[i]);
    }
  }
  return count;
}

const JsonBlock: React.FC<{ text: string; className?: string }> = React.memo(({ text, className }) => {
  const parsed = React.useMemo<{ ok: boolean; value: unknown }>(() => {
    try {
      return { ok: true, value: JSON.parse(text) };
    } catch {
      return { ok: false, value: null };
    }
  }, [text]);
  const isObject = parsed.ok && parsed.value !== null && typeof parsed.value === 'object';
  // The interactive tree mounts every node into the DOM. Fall back to highlighted source for a
  // primitive root (JsonView wants an object/array), invalid JSON, or anything too big — by bytes OR
  // node count, since compact arrays stay under the byte cap but still explode the DOM.
  const tooManyNodes = React.useMemo(
    () => (isObject ? jsonNodeCount(parsed.value, JSON_TREE_MAX_NODES) > JSON_TREE_MAX_NODES : false),
    [isObject, parsed.value],
  );
  if (!isObject || text.length > JSON_TREE_MAX_BYTES || tooManyNodes) return <CodeBlock code={text} lang="json" className={className} />;
  return (
    <TextScroll className={className}>
      <React.Suspense fallback={<div className="p-4 text-[12px] text-muted">…</div>}>
        <PreviewJson value={parsed.value as object} />
      </React.Suspense>
    </TextScroll>
  );
});
JsonBlock.displayName = 'JsonBlock';
