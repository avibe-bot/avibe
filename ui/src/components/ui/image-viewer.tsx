import * as React from 'react';

import { ImageViewerContext, type ImageViewerOpenOptions } from './image-viewer-context';
import type { ImageViewerView } from './image-viewer-lightbox';
import { LazyImageViewerLightbox } from './image-viewer-lightbox-lazy';
import { LazyDialog } from './lazy-dialog';

export { LazyImageViewerLightbox };

// A session-scoped image lightbox. ChatPage computes the ordered list of media-
// proxy image URLs in the transcript and wraps the page in a provider; any chat
// image (markdown inline image or a user attachment) opens it via ``open(src)``,
// and the lightbox pages left/right through the whole session's images. A caller
// whose images are not the transcript's — the composer's staged attachments, the
// queue strip's single file — names its own set on the open call instead (see
// ``ImageViewerOpenOptions``). Used through the optional context so the shared
// Markdown renderer keeps working (no-op) where there's no provider (e.g. the
// agent-config editor preview).
export const ImageViewerProvider: React.FC<{ images: string[]; children: React.ReactNode }> = ({
  images,
  children,
}) => {
  // Track the *displayed URL*, not an index. ``images`` is recomputed on every
  // streamed message, so a stored index would drift; and keeping the context
  // value (``open``) free of any ``images`` dependency means it stays stable, so
  // chat images don't re-render on every streaming tick. A clicked src that
  // isn't in the list (shouldn't happen for our own clean proxy URLs, but be
  // safe) still shows exactly what was clicked — paging just turns off for it.
  //
  // The set this view pages through is recorded at open time rather than
  // re-derived per render, so it stays the set the opener named for the view's
  // whole life: the session gallery growing to include this src (the queue
  // flushing into the transcript, say) cannot hand a caller-owned view paging it
  // was opened without. ``null`` means the session gallery — the transcript's own
  // images, deliberately still live so streaming keeps extending it.
  const [view, setView] = React.useState<ImageViewerView | null>(null);
  // Keep the Dialog mounted once opened so closing runs Radix's onCloseAutoFocus
  // focus restoration, while still avoiding loading the lightbox chunk before
  // any image is opened.
  const [mounted, setMounted] = React.useState(false);

  const open = React.useCallback(
    (next: string, options?: ImageViewerOpenOptions) => {
      setMounted(true);
      setView({
        src: next,
        // One mechanism, three cases: an explicitly named set, the one-image set
        // ``isolated`` asks for, or the session gallery when the caller names none.
        gallery: options?.isolated === true ? [next] : options?.gallery ?? null,
      });
    },
    [],
  );
  const close = React.useCallback(() => setView(null), []);
  const fail = React.useCallback(() => {
    setView(null);
    setMounted(false);
  }, []);
  const selectSrc = React.useCallback((fromSrc: string, nextSrc: string) => {
    setView((cur) => (cur?.src === fromSrc ? { ...cur, src: nextSrc } : cur));
  }, []);

  const ctx = React.useMemo(() => ({ open }), [open]);

  return (
    <ImageViewerContext.Provider value={ctx}>
      {children}
      {mounted ? (
        <LazyDialog onFailed={fail}>
          <LazyImageViewerLightbox
            view={view}
            images={images}
            onSelectSrc={selectSrc}
            onClose={close}
          />
        </LazyDialog>
      ) : null}
    </ImageViewerContext.Provider>
  );
};
