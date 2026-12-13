/* @vitest-environment jsdom */

import { cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ImageViewerContext } from './image-viewer-context';
import { ChatImage } from './chat-image';

afterEach(cleanup);

describe('ChatImage', () => {
  it('loads the WebP thumbnail inline while keeping lightbox and download pointed at the original URL', () => {
    const open = vi.fn();
    const { container } = render(
      <ImageViewerContext.Provider value={{ open }}>
        <ChatImage src="/api/media/shot_1?w=1600&h=1000" alt="Screenshot" width={1600} height={1000} />
      </ImageViewerContext.Provider>,
    );

    const img = container.querySelector('img') as HTMLImageElement;
    expect(img.getAttribute('src')).toBe('/api/media/shot_1/thumb?w=800');

    // Lightbox opens full-resolution original URL.
    fireEvent.click(img);
    expect(open).toHaveBeenCalledWith('/api/media/shot_1?w=1600&h=1000');

    // Download anchor targets original URL with download=1.
    const anchor = container.querySelector('a') as HTMLAnchorElement;
    expect(anchor.getAttribute('href')).toBe('/api/media/shot_1?w=1600&h=1000&download=1');

    // If the thumbnail fails, fall back once to the original URL.
    fireEvent.error(img);
    expect(img.getAttribute('src')).toBe('/api/media/shot_1?w=1600&h=1000');
  });
});
