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
export const LARGE_MEDIA_THUMB_WIDTH = 1600;
const CONVERTIBLE_IMAGE_EXT = new Set(['heic', 'heif', 'avif']);
const CONVERTIBLE_IMAGE_MIME = new Set(['image/heic', 'image/heif', 'image/avif']);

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

function eligibleMediaBasePath(url: string): string | null {
  if (!url || url.includes('#')) return null;
  const queryIndex = url.indexOf('?');
  const path = queryIndex >= 0 ? url.slice(0, queryIndex) : url;
  const query = queryIndex >= 0 ? url.slice(queryIndex + 1) : '';
  if (!MEDIA_TOKEN_PATH_RE.test(path)) return null;
  if (query && !isDimensionHintOnlyQuery(query)) return null;
  return path;
}

export function toMediaThumbUrl(url: string, width = DEFAULT_THUMB_WIDTH): string {
  const path = eligibleMediaBasePath(url);
  if (!path) return url;
  const normalizedWidth = Number.isFinite(width) && width > 0 ? Math.round(width) : DEFAULT_THUMB_WIDTH;
  return `${path}/thumb?w=${normalizedWidth}`;
}

export function toMediaMetaUrl(url: string): string | null {
  const path = eligibleMediaBasePath(url);
  return path ? `${path}/meta` : null;
}

export function isBrowserConvertibleImage(
  name?: string | null,
  mime?: string | null,
  serverExt?: string | null,
): boolean {
  const baseMime = (mime || '').split(';')[0].trim().toLowerCase();
  if (CONVERTIBLE_IMAGE_MIME.has(baseMime)) return true;
  if (baseMime.startsWith('image/')) return false;
  const normalizedExt = (serverExt || '').replace(/^\.+/, '').toLowerCase();
  if (normalizedExt) return CONVERTIBLE_IMAGE_EXT.has(normalizedExt);
  const baseName = (name || '').split(/[\\/]/).pop() || '';
  const dot = baseName.lastIndexOf('.');
  const nameExt = dot > 0 ? baseName.slice(dot + 1).toLowerCase() : '';
  return CONVERTIBLE_IMAGE_EXT.has(nameExt);
}

export function toMediaPreviewUrl(url: string): string {
  if (!url || url.includes('?') || url.includes('#')) return url;
  if (!MEDIA_TOKEN_PATH_RE.test(url)) return url;
  return `${url}/preview`;
}
