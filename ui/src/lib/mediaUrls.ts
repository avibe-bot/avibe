// Helpers for deriving same-origin WebP thumbnail and faststart video preview
// URLs from opaque chat media proxy URLs (``/api/media/<token>``).
//
// Only exact ``/api/media/<token>`` paths are rewritten: sub-routes (``/meta``,
// ``/thumb``, ``/preview``), download URLs (``?download=1``), hashes, and
// external/data/blob URLs pass through unchanged. Agent-reply image URLs that
// carry only ``?w=&h=`` pixel-dimension hints are eligible for ``/thumb``.

// A letter's file (``letter_…``) has no derivatives: this computer never decodes what a stranger sent.
const MEDIA_TOKEN_PATH_RE = /^\/api\/media\/(?!letter_)[^/?#]+$/;
const POSITIVE_INT_RE = /^[1-9]\d*$/;
const DEFAULT_THUMB_WIDTH = 800;

function isDimensionHintOnlyQuery(query: string): boolean {
  const params = new URLSearchParams(query);
  let count = 0;
  for (const [key, value] of params.entries()) {
    if ((key !== 'w' && key !== 'h') || !POSITIVE_INT_RE.test(value)) {
      return false;
    }
    count += 1;
  }
  return count > 0;
}

export function toMediaThumbUrl(url: string, width = DEFAULT_THUMB_WIDTH): string {
  if (!url || url.includes('#')) return url;
  const queryIndex = url.indexOf('?');
  const path = queryIndex >= 0 ? url.slice(0, queryIndex) : url;
  const query = queryIndex >= 0 ? url.slice(queryIndex + 1) : '';
  if (!MEDIA_TOKEN_PATH_RE.test(path)) return url;
  if (query && !isDimensionHintOnlyQuery(query)) return url;
  const normalizedWidth = Number.isFinite(width) && width > 0 ? Math.round(width) : DEFAULT_THUMB_WIDTH;
  return `${path}/thumb?w=${normalizedWidth}`;
}

export function toMediaPreviewUrl(url: string): string {
  if (!url || url.includes('?') || url.includes('#')) return url;
  if (!MEDIA_TOKEN_PATH_RE.test(url)) return url;
  return `${url}/preview`;
}
