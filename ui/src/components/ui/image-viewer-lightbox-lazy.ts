import { lazyPage } from '@/lib/lazyPage';

/** The image lightbox and its zoom/pan library, fetched on first open or idle prefetch
 *  (docs/plans/web-ui-first-load.md): a conversation's first screen mounts ImageViewerProvider
 *  with no lightbox open. */
export const LazyImageViewerLightbox = lazyPage(() =>
  import('./image-viewer-lightbox').then((module) => module.ImageViewerLightbox),
);
