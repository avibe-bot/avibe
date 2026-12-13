import { describe, expect, it } from 'vitest';

import { toMediaPreviewUrl, toMediaThumbUrl } from './mediaUrls';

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
});
