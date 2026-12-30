/* @vitest-environment jsdom */

// The lightbox pages through the session's gallery. One caller — the queue strip
// — shows files that are NOT in that gallery and must not start paging through
// it when they arrive there, which happens on every flush. So "on its own" is a
// property of the open call, and these tests are what make it one.

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { RouteSurfaceActivityBoundary } from '../RouteSurfaceActivityBoundary';
import en from '../../i18n/en.json';
import { MotionPreferenceContext } from '@/lib/motion';
import { ImageViewerProvider, LazyImageViewerLightbox } from './image-viewer';
import { useImageViewer, type ImageViewerOpenOptions } from './image-viewer-context';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const GALLERY = ['/api/media/med_1', '/api/media/med_2', '/api/media/med_3'];

const Opener: React.FC<{ src: string; options?: ImageViewerOpenOptions }> = ({ src, options }) => {
  const viewer = useImageViewer();
  return (
    <button type="button" onClick={() => viewer?.open(src, options)}>
      open
    </button>
  );
};

const mount = (options?: ImageViewerOpenOptions, images: string[] = GALLERY) =>
  render(
    <I18nextProvider i18n={i18n}>
      <ImageViewerProvider images={images}>
        <Opener src={GALLERY[0]} options={options} />
      </ImageViewerProvider>
    </I18nextProvider>,
  );

const paging = () => ({
  next: screen.queryByLabelText('Next'),
  previous: screen.queryByLabelText('Previous'),
  counter: screen.queryByText('1 / 3'),
});

const transformScale = (element: Element | null): number => {
  if (!(element instanceof HTMLElement)) return 1;
  const inline = element.getAttribute('style') ?? '';
  const inlineScale = inline.match(/scale\(([-+]?\d*\.?\d+)\)/)?.[1];
  if (inlineScale) return Number(inlineScale);
  const transform = window.getComputedStyle(element).transform;
  const matrix = transform.match(/^matrix\(([^)]+)\)$/)?.[1]?.split(',').map(Number);
  return matrix && matrix.length >= 2 ? Math.hypot(matrix[0], matrix[1]) : 1;
};

// The lightbox is fetched on first open; load it once so these tests exercise its interactions synchronously.
beforeAll(async () => { await LazyImageViewerLightbox.preload(); });
// The zoom stage observes its own box; jsdom has no layout to report.
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('ImageViewerProvider — paging belongs to the gallery, not to every image', () => {
  it('pages through the gallery for an ordinary chat image', () => {
    mount();
    fireEvent.click(screen.getByText('open'));

    expect(paging().next).not.toBeNull();
    expect(paging().previous).not.toBeNull();
    expect(paging().counter).not.toBeNull();
  });

  // The same src, in the same gallery: only the open call differs.
  it('shows an isolated image on its own even when it is in the gallery', () => {
    mount({ isolated: true });
    fireEvent.click(screen.getByText('open'));

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(paging().next).toBeNull();
    expect(paging().previous).toBeNull();
    expect(paging().counter).toBeNull();
  });

  // What actually happens to a queued file: the queue flushes while the viewer
  // is open and the transcript — hence the gallery — grows to include it. An
  // isolated view must not acquire controls it was opened without.
  it('stays on its own when the gallery grows underneath it', () => {
    const view = mount({ isolated: true }, []);
    fireEvent.click(screen.getByText('open'));

    view.rerender(
      <I18nextProvider i18n={i18n}>
        <ImageViewerProvider images={GALLERY}>
          <Opener src={GALLERY[0]} options={{ isolated: true }} />
        </ImageViewerProvider>
      </I18nextProvider>,
    );

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(paging().next).toBeNull();
    expect(paging().counter).toBeNull();
  });

  // Arrow keys are the same faculty as the buttons, so they answer to the same
  // rule rather than to a second one that could drift from it.
  it('ignores the arrow keys for an isolated image', () => {
    mount({ isolated: true });
    fireEvent.click(screen.getByText('open'));

    fireEvent.keyDown(window, { key: 'ArrowRight' });

    expect(document.querySelector('img[src="/api/media/med_1"]')).not.toBeNull();
    expect(document.querySelector('img[src="/api/media/med_2"]')).toBeNull();
  });

  it('restores focus to the image opener after closing', async () => {
    mount({ isolated: true });
    const opener = screen.getByText('open');
    opener.focus();
    fireEvent.click(opener);
    const dialog = screen.getByRole('dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    fireEvent.click(screen.getByLabelText('Close'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(opener);
  });

  it('closes on Escape either way', () => {
    mount({ isolated: true });
    fireEvent.click(screen.getByText('open'));
    fireEvent.keyDown(window, { key: 'Escape' });

    expect(screen.queryByRole('dialog')).toBeNull();
  });
});

// The other caller outside the transcript: the composer stages images that are
// not in the session gallery yet, and previewing one before sending must page
// through those and only those.
describe('ImageViewerProvider — a caller-named gallery is the one it pages', () => {
  const STAGED = ['/api/media/staged_1', '/api/media/staged_2'];

  const mountStaged = (images: string[] = GALLERY) =>
    render(
      <I18nextProvider i18n={i18n}>
        <ImageViewerProvider images={images}>
          <Opener src={STAGED[0]} options={{ gallery: STAGED }} />
        </ImageViewerProvider>
      </I18nextProvider>,
    );

  const shown = () => document.querySelector('[role="dialog"] img')?.getAttribute('src');

  it('pages within the named set instead of the session gallery', () => {
    mountStaged();
    fireEvent.click(screen.getByText('open'));

    expect(screen.getByText('1 / 2')).toBeTruthy();
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(shown()).toBe(STAGED[1]);
    // Wrapping stays in the named set rather than continuing into the gallery.
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(shown()).toBe(STAGED[0]);
  });

  it('keeps its set when the session gallery changes underneath it', () => {
    const view = mountStaged([]);
    fireEvent.click(screen.getByText('open'));

    view.rerender(
      <I18nextProvider i18n={i18n}>
        <ImageViewerProvider images={GALLERY}>
          <Opener src={STAGED[0]} options={{ gallery: STAGED }} />
        </ImageViewerProvider>
      </I18nextProvider>,
    );

    expect(screen.getByText('1 / 2')).toBeTruthy();
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(shown()).toBe(STAGED[1]);
  });

  it('shows a single staged image on its own', () => {
    render(
      <I18nextProvider i18n={i18n}>
        <ImageViewerProvider images={GALLERY}>
          <Opener src={STAGED[0]} options={{ gallery: [STAGED[0]] }} />
        </ImageViewerProvider>
      </I18nextProvider>,
    );
    fireEvent.click(screen.getByText('open'));

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(screen.queryByLabelText('Next')).toBeNull();
    expect(screen.queryByLabelText('Previous')).toBeNull();
  });
});

describe('ImageViewerProvider — retained route activity owns global keys', () => {
  const retained = (active: boolean, options?: ImageViewerOpenOptions) => (
    <I18nextProvider i18n={i18n}>
      <MemoryRouter>
        <RouteSurfaceActivityBoundary active={active}>
          <div hidden={!active} inert={!active || undefined} aria-hidden={!active || undefined}>
            <ImageViewerProvider images={GALLERY}>
              <Opener src={GALLERY[0]} options={options} />
            </ImageViewerProvider>
          </div>
        </RouteSurfaceActivityBoundary>
      </MemoryRouter>
    </I18nextProvider>
  );

  it.each(['Escape', 'ArrowLeft', 'ArrowRight'] as const)(
    'passes hidden %s to the foreground while retaining the open image',
    (key) => {
    const view = render(retained(true));
    fireEvent.click(screen.getByText('open'));
    const image = document.querySelector('img');
    expect(image?.getAttribute('src')).toBe(GALLERY[0]);

    view.rerender(retained(false));
    const foreground = vi.fn();
    window.addEventListener('keydown', foreground);
    try {
      fireEvent.keyDown(window, { key });
      expect(foreground).toHaveBeenCalledTimes(1);
      expect(document.querySelector('img')).toBe(image);
      expect(document.querySelector('img')?.getAttribute('src')).toBe(GALLERY[0]);
      expect(document.querySelector('[role="dialog"]')).not.toBeNull();
      expect(document.querySelector('[role="dialog"]')?.getAttribute('aria-hidden')).toBe('true');
    } finally {
      window.removeEventListener('keydown', foreground);
    }
    },
  );

  it('restores foreground capture after repeated suspension without replacing the viewer instance', () => {
    const view = render(retained(true));
    fireEvent.click(screen.getByText('open'));
    const image = document.querySelector('img');
    expect(image).not.toBeNull();

    for (let cycle = 0; cycle < 2; cycle += 1) {
      view.rerender(retained(false));
      view.rerender(retained(true));
    }
    expect(document.querySelector('img')).toBe(image);
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(document.querySelector('img')?.getAttribute('src')).toBe(GALLERY[1]);

    const recordingAbort = vi.fn();
    window.addEventListener('keydown', recordingAbort);
    try {
      fireEvent.keyDown(window, { key: 'Escape' });
      expect(recordingAbort).not.toHaveBeenCalled();
      expect(screen.queryByRole('dialog')).toBeNull();
    } finally {
      window.removeEventListener('keydown', recordingAbort);
    }
  });

  it('retains the zoom transform across suspension and resume', async () => {
    const view = render(retained(true));
    fireEvent.click(screen.getByText('open'));
    const image = document.querySelector('img');
    const transform = document.querySelector('.react-transform-component');
    expect(image).not.toBeNull();
    expect(transform).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }));
    await waitFor(() => expect(transformScale(transform)).toBeGreaterThan(1));
    const zoomedScale = transformScale(transform);

    view.rerender(retained(false));
    view.rerender(retained(true));
    expect(document.querySelector('img')).toBe(image);
    expect(transformScale(document.querySelector('.react-transform-component'))).toBeCloseTo(zoomedScale);
  });

  it('keeps isolated image semantics after returning to the foreground', () => {
    const view = render(retained(true, { isolated: true }));
    fireEvent.click(screen.getByText('open'));
    view.rerender(retained(false, { isolated: true }));
    view.rerender(retained(true, { isolated: true }));

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(screen.queryByLabelText('Next')).toBeNull();
    expect(screen.queryByLabelText('Previous')).toBeNull();
    expect(document.querySelector('img')?.getAttribute('src')).toBe(GALLERY[0]);
    fireEvent.keyDown(window, { key: 'ArrowRight' });
    expect(document.querySelector('img')?.getAttribute('src')).toBe(GALLERY[0]);
  });
});

// Touch dismissal is tested through the real zoom wrapper and modal. The existing
// paging suite cannot catch gesture ownership, release thresholds or cancellation.
describe('ImageViewerProvider — touch paging and dismissal', () => {
  const touch = (target: Element, type: string, x: number, y: number, time: number, count = 1) => {
    const point = { identifier: 1, clientX: x, clientY: y, pageX: x, pageY: y, target };
    const event = new Event(type, { bubbles: true, cancelable: true });
    Object.defineProperties(event, {
      timeStamp: { value: time },
      touches: { value: type === 'touchend' || type === 'touchcancel' ? [] : Array.from({ length: count }, (_, i) => ({ ...point, identifier: i + 1, clientX: x + i * 40 })) },
      changedTouches: { value: [point] },
    });
    fireEvent(target, event);
    return event;
  };
  const setup = (reduced = false, initial = GALLERY[0], images = GALLERY) => {
    render(<MotionPreferenceContext.Provider value={reduced}>
      <I18nextProvider i18n={i18n}><ImageViewerProvider images={images}>
        <Opener src={initial} />
      </ImageViewerProvider></I18nextProvider>
    </MotionPreferenceContext.Provider>);
    screen.getByText('open').focus();
    fireEvent.click(screen.getByText('open'));
    const wrapper = document.querySelector('.react-transform-wrapper')!;
    return { wrapper, stage: wrapper.parentElement! };
  };
  const finish = async () => {
    await act(async () => { await vi.advanceTimersByTimeAsync(400); });
    // Radix queues focus restoration after React commits the modal unmount.
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  };
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it('follows a vertical drag 1:1, shrinks, fades chrome and restores a short slow release', async () => {
    const { wrapper, stage } = setup();
    touch(wrapper, 'touchstart', 200, 200, 0);
    touch(wrapper, 'touchmove', 200, 205, 50);
    expect(stage.style.translate).toBe('0px 0px');
    touch(wrapper, 'touchmove', 200, 240, 500);
    expect(stage.style.translate).toBe('0px 40px');
    expect(Number(stage.style.scale)).toBeLessThan(1);
    expect(screen.getByLabelText('Close').parentElement!.style.opacity).toBe('0');
    expect(screen.getByText('1 / 3').style.opacity).toBe('0');
    expect(screen.getByText('1 / 3').style.transition).toContain('160ms');
    touch(wrapper, 'touchend', 200, 240, 700);
    expect(stage.style.translate).toBe('0px 0px');
    expect(stage.style.transition).toContain('290ms');
    expect(screen.getByText('1 / 3').style.opacity).toBe('1');
    fireEvent.click(wrapper); // The synthesized click following a drag must not close it.
    await finish();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it.each(['distance', 'velocity'])('dismisses by %s and restores focus', async (kind) => {
    const { wrapper } = setup();
    touch(wrapper, 'touchstart', 200, 100, 0);
    const dy = kind === 'distance' ? window.innerHeight * 0.2 : 40;
    const time = kind === 'distance' ? 1000 : 50;
    touch(wrapper, 'touchmove', 200, 100 + dy, time);
    touch(wrapper, 'touchend', 200, 100 + dy, time + 1);
    await finish();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(screen.getByText('open'));
  });

  it('does not turn an old fast movement into a flick after the finger pauses', async () => {
    const { wrapper } = setup();
    touch(wrapper, 'touchstart', 200, 100, 0);
    touch(wrapper, 'touchmove', 200, 150, 20);
    touch(wrapper, 'touchend', 200, 150, 500);
    await finish();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it.each([10, window.innerWidth - 10, 20, window.innerWidth - 20])('yields the edge at x=%s', async (x) => {
    const { wrapper, stage } = setup();
    touch(wrapper, 'touchstart', x, 100, 0);
    touch(wrapper, 'touchmove', x, 400, 40);
    touch(wrapper, 'touchend', x, 400, 50);
    await finish();
    expect(stage.style.translate).toBe('0px 0px');
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('never turns a horizontal start into vertical dismissal', async () => {
    const { wrapper, stage } = setup();
    touch(wrapper, 'touchstart', 100, 100, 0);
    touch(wrapper, 'touchmove', 120, 110, 20);
    touch(wrapper, 'touchmove', 120, 500, 50);
    touch(wrapper, 'touchend', 120, 500, 60);
    fireEvent.click(wrapper);
    await finish();
    expect(stage.style.translate).toBe('0px 0px');
    expect(screen.getByText('1 / 3')).toBeTruthy();
  });

  it.each(['distance', 'velocity'])('slides to the adjacent image by %s and synchronizes the controls', async (kind) => {
    const { wrapper, stage } = setup(false, GALLERY[1]);
    const dx = kind === 'distance' ? window.innerWidth * 0.3 : 60;
    const time = kind === 'distance' ? 500 : 50;
    touch(wrapper, 'touchstart', 400, 300, 0);
    touch(wrapper, 'touchmove', 400 - dx, 310, time);
    expect(stage.style.translate).toBe(`${-dx}px 0px`);
    const next = document.querySelector('[data-viewer-neighbor="next"]') as HTMLElement;
    expect(next.style.visibility).toBe('visible');
    expect(next.querySelector('img')?.getAttribute('src')).toBe(GALLERY[2]);
    expect(next.style.translate).toBe(`${window.innerWidth - dx}px 0px`);
    expect(screen.getByText('2 / 3').style.opacity).toBe('1');
    touch(wrapper, 'touchend', 400 - dx, 310, time + 1);
    await finish();
    expect(screen.getByText('3 / 3')).toBeTruthy();
    expect(document.querySelector('.react-transform-component img')?.getAttribute('src')).toBe(GALLERY[2]);
    expect(screen.getByLabelText('Download').getAttribute('href')).toContain('med_3');
    fireEvent.click(screen.getByLabelText('Previous'));
    expect(screen.getByText('2 / 3')).toBeTruthy();
  });

  it('pages right and never switches its locked axis to dismissal', async () => {
    const { wrapper } = setup(false, GALLERY[1]);
    touch(wrapper, 'touchstart', 200, 200, 0);
    touch(wrapper, 'touchmove', 240, 205, 100);
    touch(wrapper, 'touchmove', 500, 600, 500);
    touch(wrapper, 'touchend', 500, 600, 700);
    await finish();
    expect(screen.getByText('1 / 3')).toBeTruthy();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it.each([false, true])('returns a short paused horizontal drag (reduced=%s)', async (reduced) => {
    const { wrapper, stage } = setup(reduced, GALLERY[1]);
    touch(wrapper, 'touchstart', 300, 300, 0);
    touch(wrapper, 'touchmove', 250, 300, 20);
    touch(wrapper, 'touchend', 250, 300, 500);
    expect(stage.style.translate).toBe('0px 0px');
    if (reduced) expect(stage.style.transition).toBe('none');
    else expect(stage.style.transition).toContain('290ms');
    await finish();
    expect(screen.getByText('2 / 3')).toBeTruthy();
  });

  it.each([{ initial: GALLERY[0], dx: 300 }, { initial: GALLERY[2], dx: -300 }])('rubber bands at the end without wrapping ($initial)', async ({ initial, dx }) => {
    const { wrapper, stage } = setup(false, initial);
    touch(wrapper, 'touchstart', 400, 300, 0);
    touch(wrapper, 'touchmove', 400 + dx, 300, 30);
    const x = Number.parseFloat(stage.style.translate);
    expect(Math.abs(x)).toBeGreaterThan(0);
    expect(Math.abs(x)).toBeLessThan(64);
    touch(wrapper, 'touchend', 400 + dx, 300, 40);
    await finish();
    expect(document.querySelector('.react-transform-component img')?.getAttribute('src')).toBe(initial);
    expect(stage.style.translate).toBe('0px 0px');
  });

  it.each(['pinch', 'touchcancel'])('cancels horizontal navigation on %s', async (kind) => {
    const { wrapper } = setup(false, GALLERY[1]);
    touch(wrapper, 'touchstart', 400, 300, 0);
    touch(wrapper, 'touchmove', 100, 300, 50);
    if (kind === 'pinch') touch(wrapper, 'touchstart', 100, 300, 60, 2);
    else touch(wrapper, 'touchcancel', 100, 300, 60);
    touch(wrapper, 'touchend', 100, 300, 70);
    await finish();
    expect(screen.getByText('2 / 3')).toBeTruthy();
  });

  it('lets a pinch interrupt the pending page settlement', async () => {
    const { wrapper } = setup(false, GALLERY[1]);
    touch(wrapper, 'touchstart', 400, 300, 0);
    touch(wrapper, 'touchmove', 100, 300, 50);
    touch(wrapper, 'touchend', 100, 300, 60);
    touch(wrapper, 'touchstart', 200, 300, 70, 2);
    await finish();
    expect(screen.getByText('2 / 3')).toBeTruthy();
  });

  it('yields horizontal gestures to the left edge, controls, zoom and a single-image view', async () => {
    const { wrapper, stage } = setup(false, GALLERY[1]);
    for (const [target, x] of [[wrapper, 10], [screen.getByLabelText('Close'), 400]] as const) {
      touch(target, 'touchstart', x, 300, 0);
      touch(target, 'touchmove', x - 300, 300, 50);
      touch(target, 'touchend', x - 300, 300, 60);
      await finish();
      expect(screen.getByText('2 / 3')).toBeTruthy();
      expect(stage.style.translate).toBe('0px 0px');
    }
    fireEvent.click(screen.getByLabelText('Zoom in'));
    await finish();
    expect(transformScale(document.querySelector('.react-transform-component'))).toBeGreaterThan(1);
    touch(wrapper, 'touchstart', 400, 300, 1000);
    touch(wrapper, 'touchmove', 100, 300, 1050);
    touch(wrapper, 'touchend', 100, 300, 1060);
    await finish();
    expect(screen.getByText('2 / 3')).toBeTruthy();
    cleanup();
    const single = setup(false, GALLERY[0], [GALLERY[0]]);
    touch(single.wrapper, 'touchstart', 400, 300, 2000);
    touch(single.wrapper, 'touchmove', 100, 300, 2050);
    touch(single.wrapper, 'touchend', 100, 300, 2060);
    await finish();
    expect(single.stage.style.translate).toBe('0px 0px');
    expect(screen.queryByLabelText('Next')).toBeNull();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('keeps reduced-motion paging finger-driven and commits without an exit slide', async () => {
    const { wrapper, stage } = setup(true, GALLERY[1]);
    touch(wrapper, 'touchstart', 400, 300, 0);
    touch(wrapper, 'touchmove', 100, 300, 100);
    expect(stage.style.translate).toBe('-300px 0px');
    touch(wrapper, 'touchend', 100, 300, 110);
    expect(screen.getByText('3 / 3')).toBeTruthy();
    expect(stage.style.translate).toBe('0px 0px');
    expect(stage.style.transition).toBe('none');
  });

  it('rubber bands upward within 24px and never dismisses an upward drag', async () => {
    const { wrapper, stage } = setup();
    touch(wrapper, 'touchstart', 200, 500, 0);
    touch(wrapper, 'touchmove', 200, 100, 40);
    const y = Number.parseFloat(stage.style.translate.split(' ')[1]);
    expect(y).toBeGreaterThanOrEqual(-24);
    expect(y).toBeLessThan(0);
    touch(wrapper, 'touchend', 200, 100, 50);
    await finish();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it.each(['touchcancel', 'pinch'])('cancels dismissal on %s even past the threshold', async (kind) => {
    const { wrapper, stage } = setup();
    touch(wrapper, 'touchstart', 200, 100, 0);
    touch(wrapper, 'touchmove', 200, 400, 50);
    if (kind === 'pinch') touch(wrapper, 'touchstart', 200, 400, 60, 2);
    else touch(wrapper, 'touchcancel', 200, 400, 60);
    touch(wrapper, 'touchend', 200, 400, 80);
    await finish();
    expect(stage.style.translate).toBe('0px 0px');
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('leaves a zoomed image to the real zoom/pan library', async () => {
    const { wrapper, stage } = setup();
    fireEvent.click(screen.getByLabelText('Zoom in'));
    await finish();
    expect(transformScale(document.querySelector('.react-transform-component'))).toBeGreaterThan(1);
    touch(wrapper, 'touchstart', 200, 100, 500);
    touch(wrapper, 'touchmove', 200, 400, 550);
    touch(wrapper, 'touchend', 200, 400, 560);
    await finish();
    expect(stage.style.translate).toBe('0px 0px');
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('reduces motion to following the finger and fading without shrink or exit travel', async () => {
    const { wrapper, stage } = setup(true);
    touch(wrapper, 'touchstart', 200, 100, 0);
    touch(wrapper, 'touchmove', 200, 140, 500);
    expect(stage.style.scale).toBe('1');
    touch(wrapper, 'touchend', 200, 140, 700);
    expect(stage.style.transition).toBe('none');
    touch(wrapper, 'touchstart', 200, 100, 1000);
    touch(wrapper, 'touchmove', 200, 400, 1050);
    touch(wrapper, 'touchend', 200, 400, 1060);
    expect(stage.style.translate).toBe('0px 300px');
    expect(stage.style.transition).toBe('opacity 140ms linear');
    await finish();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('keeps desktop mouse, arrow buttons and the backdrop click paths', async () => {
    const { wrapper, stage } = setup();
    fireEvent.mouseDown(wrapper, { clientX: 200, clientY: 100 });
    fireEvent.mouseMove(window, { clientX: 200, clientY: 400 });
    fireEvent.mouseUp(window);
    expect(stage.style.translate).toBe('0px 0px');
    fireEvent.click(screen.getByLabelText('Next'));
    expect(screen.getByText('2 / 3')).toBeTruthy();
    fireEvent.keyDown(window, { key: 'ArrowLeft' });
    expect(screen.getByText('1 / 3')).toBeTruthy();
    fireEvent.pointerDown(screen.getByRole('dialog'));
    fireEvent.click(screen.getByRole('dialog'), { clientX: 1, clientY: 1 });
    await finish();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('retries a failed lightbox image on backoff and focus, and cleans up on close', () => {
    vi.useFakeTimers();
    const addDoc = vi.spyOn(document, 'addEventListener');
    const removeDoc = vi.spyOn(document, 'removeEventListener');
    const addWin = vi.spyOn(window, 'addEventListener');
    const removeWin = vi.spyOn(window, 'removeEventListener');
    try {
      mount();
      fireEvent.click(screen.getByText('open'));

      const mainImg = () => document.querySelector('.react-transform-component img') as HTMLImageElement;
      const first = mainImg();
      expect(first.getAttribute('src')).toBe(GALLERY[0]);

      fireEvent.error(first);
      act(() => { vi.advanceTimersByTime(5_000); });
      const second = mainImg();
      expect(second).not.toBe(first);
      expect(second.getAttribute('src')).toBe(GALLERY[0]);

      fireEvent.error(second);
      act(() => { window.dispatchEvent(new Event('focus')); });
      const third = mainImg();
      expect(third).not.toBe(second);
      expect(third.getAttribute('src')).toBe(GALLERY[0]);

      // Closing while a retry waits clears pending retry timers and removes all added listeners.
      fireEvent.error(third);
      fireEvent.click(screen.getByLabelText('Close'));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(removeDoc.mock.calls.filter(([t]) => t === 'visibilitychange').length).toBe(
        addDoc.mock.calls.filter(([t]) => t === 'visibilitychange').length,
      );
      expect(removeWin.mock.calls.filter(([t]) => t === 'focus').length).toBe(
        addWin.mock.calls.filter(([t]) => t === 'focus').length,
      );
      // Flush Radix Dialog's 0ms close tick; no 15s/45s retry timer remains.
      act(() => { vi.advanceTimersByTime(10); });
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });
});

describe('ImageViewerProvider — converted fallback for HEIC and AVIF', () => {
  it('loads original first in lightbox, falls back to 1600px converted copy for HEIC/AVIF, and keeps original download href', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/api/media/med_heic/meta') {
        return new Response(JSON.stringify({ name: 'a.heic', content_type: 'image/heic', ext: 'heic' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url === '/api/media/med_png/meta') {
        return new Response(JSON.stringify({ name: 'a.png', content_type: 'image/png', ext: 'png' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(null, { status: 404 });
    });

    try {
      const heicGallery = ['/api/media/med_heic', '/api/media/med_png', '/api/media/letter_01KDHV00000000000000000000_0'];
      render(
        <I18nextProvider i18n={i18n}>
          <ImageViewerProvider images={heicGallery}>
            <Opener src={heicGallery[0]} />
          </ImageViewerProvider>
        </I18nextProvider>,
      );

      // 1. HEIC: loads original first, switches to /thumb?w=1600 on error, keeps original download link.
      fireEvent.click(screen.getByText('open'));
      const mainImg = () => document.querySelector('.react-transform-component img') as HTMLImageElement;
      expect(mainImg().getAttribute('src')).toBe('/api/media/med_heic');
      expect(screen.getByLabelText('Download').getAttribute('href')).toBe('/api/media/med_heic?download=1');

      fireEvent.error(mainImg());
      await waitFor(() => expect(mainImg().getAttribute('src')).toBe('/api/media/med_heic/thumb?w=1600'));
      expect(screen.getByLabelText('Download').getAttribute('href')).toBe('/api/media/med_heic?download=1');

      // 2. Closing and reopening tries the original first again.
      fireEvent.click(screen.getByLabelText('Close'));
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      fireEvent.click(screen.getByText('open'));
      expect(mainImg().getAttribute('src')).toBe('/api/media/med_heic');

      // 3. PNG: does NOT fall back to /thumb on error.
      fireEvent.keyDown(window, { key: 'ArrowRight' });
      expect(mainImg().getAttribute('src')).toBe('/api/media/med_png');
      fireEvent.error(mainImg());
      await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith('/api/media/med_png/meta', expect.anything()));
      expect(mainImg().getAttribute('src')).toBe('/api/media/med_png');

      // 4. Letter file: never queries /meta or /thumb.
      fireEvent.keyDown(window, { key: 'ArrowRight' });
      expect(mainImg().getAttribute('src')).toBe('/api/media/letter_01KDHV00000000000000000000_0');
      const callsBefore = fetchSpy.mock.calls.length;
      fireEvent.error(mainImg());
      expect(fetchSpy.mock.calls.length).toBe(callsBefore);
      expect(mainImg().getAttribute('src')).toBe('/api/media/letter_01KDHV00000000000000000000_0');
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it('keeps backoff and window-focus retries active when the converted fallback fails transiently', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (String(input) === '/api/media/med_avif_retry/meta') {
        return new Response(JSON.stringify({ name: 'a.avif', content_type: 'image/avif', ext: 'avif' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(null, { status: 404 });
    });

    try {
      render(
        <I18nextProvider i18n={i18n}>
          <ImageViewerProvider images={['/api/media/med_avif_retry']}>
            <Opener src="/api/media/med_avif_retry" />
          </ImageViewerProvider>
        </I18nextProvider>,
      );

      fireEvent.click(screen.getByText('open'));
      const mainImg = () => document.querySelector('.react-transform-component img') as HTMLImageElement;
      expect(mainImg().getAttribute('src')).toBe('/api/media/med_avif_retry');

      fireEvent.error(mainImg());
      await waitFor(() => expect(mainImg().getAttribute('src')).toBe('/api/media/med_avif_retry/thumb?w=1600'));

      // Switch to fake timers once the async /meta fetch has resolved and the converted URL is active.
      vi.useFakeTimers();
      const firstConverted = mainImg();
      fireEvent.error(firstConverted);
      act(() => { vi.advanceTimersByTime(5_000); });
      const secondConverted = mainImg();
      expect(secondConverted).not.toBe(firstConverted);
      expect(secondConverted.getAttribute('src')).toBe('/api/media/med_avif_retry/thumb?w=1600');

      fireEvent.error(secondConverted);
      act(() => { window.dispatchEvent(new Event('focus')); });
      const thirdConverted = mainImg();
      expect(thirdConverted).not.toBe(secondConverted);
      expect(thirdConverted.getAttribute('src')).toBe('/api/media/med_avif_retry/thumb?w=1600');
    } finally {
      vi.useRealTimers();
      fetchSpy.mockRestore();
    }
  });
});
