import { describe, expect, it } from 'vitest';

import {
  LARGE_MEDIA_THUMB_WIDTH,
  isBrowserConvertibleImage,
  toMediaMetaUrl,
  toMediaPreviewUrl,
  toMediaThumbUrl,
} from './mediaUrls';

describe('mediaUrls', () => {
  describe('toMediaThumbUrl', () => {
    it('rewrites bare same-origin media token URLs to /thumb with requested width', () => {
      expect(toMediaThumbUrl('/api/media/med_1')).toBe('/api/media/med_1/thumb?w=800');
      expect(toMediaThumbUrl('/api/media/med_1', 640)).toBe('/api/media/med_1/thumb?w=640');
      expect(toMediaThumbUrl('/api/media/med_1', 0)).toBe('/api/media/med_1/thumb?w=800');
    });

    it('rewrites agent-reply image URLs that only carry w/h dimension hints', () => {
      expect(toMediaThumbUrl('/api/media/tok_3f2a?w=1536&h=1024')).toBe('/api/media/tok_3f2a/thumb?w=800');
      expect(toMediaThumbUrl('/api/media/tok_3f2a?w=1200', 1280)).toBe('/api/media/tok_3f2a/thumb?w=1280');
    });

    it('leaves downloads, other queries, sub-routes, hashes, and non-media URLs unchanged', () => {
      for (const url of [
        '/api/media/med_1?download=1',
        '/api/media/med_1?w=800&download=1',
        '/api/media/med_1?foo=bar',
        '/api/media/med_1/thumb?w=320',
        '/api/media/med_1/preview',
        '/api/media/med_1/meta',
        '/api/media/med_1#section',
        '/api/media/letter_01KDHV00000000000000000000_0',
        '/api/files/content?path=a.png',
        'https://cdn.example.com/api/media/med_1',
        'data:image/png;base64,AAA',
        'blob:http://localhost/abc',
      ]) {
        expect(toMediaThumbUrl(url)).toBe(url);
      }
    });
  });

  describe('toMediaPreviewUrl', () => {
    it('rewrites bare same-origin media token URLs to /preview', () => {
      expect(toMediaPreviewUrl('/api/media/vid_1')).toBe('/api/media/vid_1/preview');
    });

    it('leaves queried, sub-route, hashed, and non-media URLs unchanged', () => {
      for (const url of [
        '/api/media/vid_1?download=1',
        '/api/media/vid_1?w=800',
        '/api/media/vid_1/preview',
        '/api/media/vid_1/meta',
        '/api/media/vid_1#t=10',
        '/api/files/content?path=clip.mp4',
        'https://cdn.example.com/clip.mp4',
        'blob:http://localhost/abc',
      ]) {
        expect(toMediaPreviewUrl(url)).toBe(url);
      }
    });
  });

  describe('toMediaMetaUrl', () => {
    it('derives /meta for eligible media proxy URLs and rejects letter_ and non-proxy URLs', () => {
      expect(toMediaMetaUrl('/api/media/med_1')).toBe('/api/media/med_1/meta');
      expect(toMediaMetaUrl('/api/media/tok_3f2a?w=240&h=120')).toBe('/api/media/tok_3f2a/meta');
      expect(toMediaMetaUrl('/api/media/letter_01KDHV00000000000000000000_0')).toBeNull();
      expect(toMediaMetaUrl('/api/files/content?path=a.heic')).toBeNull();
      expect(toMediaMetaUrl('blob:http://localhost/abc')).toBeNull();
    });
  });

  describe('isBrowserConvertibleImage', () => {
    it('matches HEIC, HEIF, and AVIF by MIME or extension without misclassifying other images', () => {
      expect(LARGE_MEDIA_THUMB_WIDTH).toBe(1600);
      expect(isBrowserConvertibleImage('photo.heic')).toBe(true);
      expect(isBrowserConvertibleImage('photo.HEIF')).toBe(true);
      expect(isBrowserConvertibleImage('shot.avif')).toBe(true);
      expect(isBrowserConvertibleImage('photo', 'image/heic')).toBe(true);
      expect(isBrowserConvertibleImage('photo', 'image/heif; charset=binary')).toBe(true);
      expect(isBrowserConvertibleImage('photo', 'image/avif')).toBe(true);
      expect(isBrowserConvertibleImage('label', null, 'heic')).toBe(true);
      expect(isBrowserConvertibleImage('photo.heic', 'image/png', 'png')).toBe(false);
      expect(isBrowserConvertibleImage('photo.png', 'image/png', 'png')).toBe(false);
      expect(isBrowserConvertibleImage('anim.gif', 'image/gif', 'gif')).toBe(false);
    });
  });
});
