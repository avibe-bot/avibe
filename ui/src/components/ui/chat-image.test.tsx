/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ImageViewerContext } from './image-viewer-context';
import { ChatImage } from './chat-image';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
});

function setVisibilityState(state: DocumentVisibilityState) {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: state });
}

function failBoth(container: HTMLElement, thumbUrl: string, origUrl: string) {
  const img = container.querySelector('img') as HTMLImageElement;
  expect(img.getAttribute('src')).toBe(thumbUrl);
  fireEvent.error(img);
  expect(img.getAttribute('src')).toBe(origUrl);
  fireEvent.error(img);
  return img;
}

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

  it('retries after 5s, 15s, and 45s with thumbnail first and exact URLs, then stops for a missing picture', () => {
    vi.useFakeTimers();
    const orig = '/api/media/missing_1?w=1200&h=800';
    const thumb = '/api/media/missing_1/thumb?w=800';
    const { container } = render(<ChatImage src={orig} alt="Missing" width={1200} height={800} />);
    const wrapper = container.querySelector('span') as HTMLSpanElement;
    const initialStyle = wrapper.getAttribute('style');

    let prevImg = failBoth(container, thumb, orig);

    for (const delay of [5_000, 15_000, 45_000]) {
      act(() => { vi.advanceTimersByTime(delay - 1); });
      expect(container.querySelector('img')).toBe(prevImg);

      act(() => { vi.advanceTimersByTime(1); });
      const nextImg = container.querySelector('img') as HTMLImageElement;
      expect(nextImg).not.toBe(prevImg);
      expect(nextImg.getAttribute('src')).toBe(thumb);
      expect(wrapper.getAttribute('style')).toBe(initialStyle);

      prevImg = failBoth(container, thumb, orig);
    }

    // All three automatic retries are spent: no timer remains and long waits never retry again.
    expect(vi.getTimerCount()).toBe(0);
    act(() => { vi.advanceTimersByTime(60 * 60 * 1_000); });
    expect(container.querySelector('img')).toBe(prevImg);
    expect(prevImg.getAttribute('src')).toBe(orig);
  });

  it('retries once immediately on visibility return or window focus, including after automatic tries are spent', () => {
    vi.useFakeTimers();
    const orig = '/api/media/tcc_1';
    const thumb = '/api/media/tcc_1/thumb?w=800';
    const { container } = render(<ChatImage src={orig} alt="Protected" width={800} height={600} />);

    // Exhaust initial + 3 timed retries.
    let prevImg = failBoth(container, thumb, orig);
    for (const delay of [5_000, 15_000, 45_000]) {
      act(() => { vi.advanceTimersByTime(delay); });
      prevImg = failBoth(container, thumb, orig);
    }
    expect(vi.getTimerCount()).toBe(0);

    // Hidden visibilitychange must not retry.
    setVisibilityState('hidden');
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    expect(container.querySelector('img')).toBe(prevImg);

    // Returning to visible retries immediately, and a simultaneous focus event does not double-retry.
    setVisibilityState('visible');
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    const afterVis = container.querySelector('img') as HTMLImageElement;
    expect(afterVis).not.toBe(prevImg);
    expect(afterVis.getAttribute('src')).toBe(thumb);

    // Even if that attempt fails immediately, a paired focus within cooldown is ignored, and no timer restarts.
    failBoth(container, thumb, orig);
    expect(vi.getTimerCount()).toBe(0);
    act(() => { window.dispatchEvent(new Event('focus')); });
    expect(container.querySelector('img')).toBe(afterVis);

    // A later focus return after cooldown retries once and recovers cleanly.
    act(() => { vi.advanceTimersByTime(1_500); });
    act(() => { window.dispatchEvent(new Event('focus')); });
    const afterFocus = container.querySelector('img') as HTMLImageElement;
    expect(afterFocus).not.toBe(afterVis);
    expect(afterFocus.getAttribute('src')).toBe(thumb);

    fireEvent.load(afterFocus);
    expect(vi.getTimerCount()).toBe(0);
    act(() => { vi.advanceTimersByTime(60_000); });
    act(() => { window.dispatchEvent(new Event('focus')); });
    expect(container.querySelector('img')).toBe(afterFocus);
  });

  it('keeps a healthy picture timer-free, listener-free, and remount-free', () => {
    vi.useFakeTimers();
    const addDoc = vi.spyOn(document, 'addEventListener');
    const addWin = vi.spyOn(window, 'addEventListener');
    const { container } = render(
      <ChatImage src="/api/media/healthy_1" alt="Healthy" width={640} height={480} />,
    );

    const img = container.querySelector('img') as HTMLImageElement;
    fireEvent.load(img);

    expect(vi.getTimerCount()).toBe(0);
    expect(addDoc.mock.calls.filter(([type]) => type === 'visibilitychange')).toHaveLength(0);
    expect(addWin.mock.calls.filter(([type]) => type === 'focus')).toHaveLength(0);

    act(() => { vi.advanceTimersByTime(60_000); });
    act(() => { window.dispatchEvent(new Event('focus')); });
    expect(container.querySelector('img')).toBe(img);
  });

  it('cleans up timers and listeners on unmount and on src change while a retry waits', () => {
    vi.useFakeTimers();
    const addDoc = vi.spyOn(document, 'addEventListener');
    const removeDoc = vi.spyOn(document, 'removeEventListener');
    const addWin = vi.spyOn(window, 'addEventListener');
    const removeWin = vi.spyOn(window, 'removeEventListener');

    const { container, rerender, unmount } = render(
      <ChatImage src="/api/media/first_1" alt="First" width={400} height={300} />,
    );
    failBoth(container, '/api/media/first_1/thumb?w=800', '/api/media/first_1');
    expect(vi.getTimerCount()).toBe(1);
    expect(addDoc.mock.calls.filter(([type]) => type === 'visibilitychange')).toHaveLength(1);
    expect(addWin.mock.calls.filter(([type]) => type === 'focus')).toHaveLength(1);

    // Changing src cancels the pending timer and listeners immediately without double-loading the new src.
    rerender(<ChatImage src="/api/media/second_2" alt="Second" width={400} height={300} />);
    expect(vi.getTimerCount()).toBe(0);
    expect(removeDoc.mock.calls.filter(([type]) => type === 'visibilitychange')).toHaveLength(1);
    expect(removeWin.mock.calls.filter(([type]) => type === 'focus')).toHaveLength(1);
    const secondImg = container.querySelector('img') as HTMLImageElement;
    expect(secondImg.getAttribute('src')).toBe('/api/media/second_2/thumb?w=800');
    fireEvent.load(secondImg);
    act(() => { vi.advanceTimersByTime(60_000); });
    expect(container.querySelector('img')).toBe(secondImg);

    // Returning to the first src starts fresh, and unmounting while a retry waits cleans everything up.
    rerender(<ChatImage src="/api/media/first_1" alt="First again" width={400} height={300} />);
    failBoth(container, '/api/media/first_1/thumb?w=800', '/api/media/first_1');
    expect(vi.getTimerCount()).toBe(1);

    unmount();
    expect(vi.getTimerCount()).toBe(0);
    expect(removeDoc.mock.calls.filter(([type]) => type === 'visibilitychange')).toHaveLength(2);
    expect(removeWin.mock.calls.filter(([type]) => type === 'focus')).toHaveLength(2);
  });

  it('retries non-media URLs with identical src via element remount', () => {
    vi.useFakeTimers();
    const url = 'https://example.test/photo.png';
    const { container } = render(<ChatImage src={url} alt="External" width={300} height={200} />);
    const first = container.querySelector('img') as HTMLImageElement;
    expect(first.getAttribute('src')).toBe(url);

    fireEvent.error(first);
    expect(vi.getTimerCount()).toBe(1);

    act(() => { vi.advanceTimersByTime(5_000); });
    const retried = container.querySelector('img') as HTMLImageElement;
    expect(retried).not.toBe(first);
    expect(retried.getAttribute('src')).toBe(url);
  });

  it('holds measured height on a no-dimensions broken image across retries and drops it on load or src change', () => {
    vi.useFakeTimers();
    const { container, rerender } = render(<ChatImage src="/api/media/nodims_1" alt="chart" />);
    const wrapper = container.querySelector('span') as HTMLSpanElement;
    const img = container.querySelector('img') as HTMLImageElement;
    vi.spyOn(img, 'getBoundingClientRect').mockReturnValue({
      width: 48, height: 30, top: 0, left: 0, right: 48, bottom: 30, x: 0, y: 0, toJSON: () => ({}),
    });

    fireEvent.error(img); // thumb fails -> switches to original, does not hold yet
    expect(wrapper.style.minHeight).toBe('');

    fireEvent.error(img); // original fails -> holds failed height
    expect(wrapper.style.minHeight).toBe('30px');

    act(() => { vi.advanceTimersByTime(5_000); });
    expect(wrapper.style.minHeight).toBe('30px');

    // Changing src clears the held height immediately.
    rerender(<ChatImage src="/api/media/nodims_2" alt="chart" />);
    expect(wrapper.style.minHeight).toBe('');

    // Loading clears the held height as well.
    const secondImg = container.querySelector('img') as HTMLImageElement;
    vi.spyOn(secondImg, 'getBoundingClientRect').mockReturnValue({
      width: 48, height: 28, top: 0, left: 0, right: 48, bottom: 28, x: 0, y: 0, toJSON: () => ({}),
    });
    fireEvent.error(secondImg);
    fireEvent.error(secondImg);
    expect(wrapper.style.minHeight).toBe('28px');

    act(() => { vi.advanceTimersByTime(5_000); });
    fireEvent.load(container.querySelector('img') as HTMLImageElement);
    expect(wrapper.style.minHeight).toBe('');
  });
});
