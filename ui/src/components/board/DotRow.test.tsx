// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import i18n from '@/i18n';
import type { BoardUnderLetter } from '@/lib/board';
import { MotionPreferenceContext } from '@/lib/motion';

import { DotRow } from './DotRow';

describe('DotRow', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(async () => {
    cleanup();
    await i18n.changeLanguage('zh');
  });

  it('returns null with zero layout nodes when under is empty', () => {
    const { container } = render(<DotRow under={[]} />);
    expect(container.firstChild).toBeNull();
  });

  it('renders 6 px flat dots in the exact order given, grouped by consecutive state, aria-hidden on dots, and no data-live-session pollution', () => {
    const under: BoardUnderLetter[] = ['s', 'g', 'g', 'b', 'w', 'd', 'd', 'd'];
    const { container } = render(<DotRow under={under} sessionId="ses_lead" />);

    const row = screen.getByRole('img', {
      name: '卡住 1，推进中 2，等待中 2，其中 1 个停着等，今天完成 3',
    });
    expect(row.getAttribute('data-live-under-dots')).toBe('');
    expect(row.getAttribute('data-cut')).toBeNull();
    expect(row.className).toContain('flex-nowrap');
    expect(row.className).toContain('gap-x-2.5');
    expect(row.className).toContain('overflow-hidden');
    expect(row.className).not.toContain('mask-r-from-67%');

    const groups = Array.from(row.querySelectorAll('[data-under-group]')).map((el) =>
      el.getAttribute('data-under-group'),
    );
    expect(groups).toEqual(['stuck', 'go', 'wait', 'done']);

    const dots = Array.from(row.querySelectorAll<HTMLElement>('[data-phase]'));
    expect(dots.map((d) => d.getAttribute('data-phase'))).toEqual([
      'stuck',
      'go',
      'go',
      'blocked',
      'wait',
      'done',
      'done',
      'done',
    ]);
    for (const dot of dots) {
      expect(dot.getAttribute('aria-hidden')).toBe('true');
      expect(dot.getAttribute('data-live-session')).toBeNull();
      expect(dot.className).toContain('size-1.5');
    }

    // Working dots pulse with distinct staggered delays; warm dot uses bg-warm and does not pulse.
    const workingDots = dots.filter((d) => d.getAttribute('data-phase') === 'go');
    expect(workingDots).toHaveLength(2);
    expect(workingDots[0]!.className).toContain('live-dot-pulse');
    expect(workingDots[1]!.className).toContain('live-dot-pulse');
    expect(workingDots[0]!.style.animationDelay).not.toBe(workingDots[1]!.style.animationDelay);

    const warmDot = dots.find((d) => d.getAttribute('data-phase') === 'blocked')!;
    expect(warmDot.className).toContain('bg-warm');
    expect(warmDot.className).not.toContain('live-dot-pulse');
    expect(container.querySelectorAll('[data-live-session]')).toHaveLength(0);
  });

  it('preserves non-standard letter order verbatim without re-sorting', () => {
    const { container } = render(<DotRow under={['g', 's', 'g']} />);
    const phases = Array.from(container.querySelectorAll('[data-phase]')).map((el) =>
      el.getAttribute('data-phase'),
    );
    expect(phases).toEqual(['go', 'stuck', 'go']);
  });

  it('announces a single stopped waiting Session once in both zh and en', async () => {
    const { rerender } = render(<DotRow under={['b']} />);
    expect(screen.getByRole('img', { name: '等待中 1，其中 1 个停着等' })).toBeTruthy();

    await i18n.changeLanguage('en');
    rerender(<DotRow under={['b']} />);
    expect(screen.getByRole('img', { name: 'Waiting 1, 1 of them stopped for you' })).toBeTruthy();
  });

  it('builds aria-label from uncapped under_counts in both zh and en, and fades without drawing a numeral when capped', async () => {
    const under: BoardUnderLetter[] = Array.from({ length: 60 }, () => 'd');
    // `b` (stopped for the reader) is its own count and part of waiting: 3 + 1 waiting, 1 stopped.
    const counts = { s: 1, g: 2, b: 1, w: 3, d: 233 };
    const { rerender } = render(<DotRow under={under} counts={counts} total={240} />);

    const zhRow = screen.getByRole('img', {
      name: '卡住 1，推进中 2，等待中 4，其中 1 个停着等，今天完成 233',
    });
    expect(zhRow.getAttribute('data-cut')).toBe('true');
    expect(zhRow.className).toContain('mask-r-from-67%');
    expect(zhRow.textContent).toBe('');

    await i18n.changeLanguage('en');
    rerender(<DotRow under={under} counts={counts} total={240} />);
    const enRow = screen.getByRole('img', {
      name: 'Stuck 1, Working 2, Waiting 4, 1 of them stopped for you, Done today 233',
    });
    expect(enRow.textContent).toBe('');
  });

  it('fades the right third when visual width overflows (scrollWidth > clientWidth)', () => {
    const origScrollWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollWidth');
    const origClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth');
    Object.defineProperty(HTMLElement.prototype, 'scrollWidth', { configurable: true, get: () => 260 });
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get: () => 120 });
    try {
      render(<DotRow under={['d', 'd', 'd', 'd', 'd', 'd']} />);
      const row = screen.getByRole('img', { name: '今天完成 6' });
      expect(row.getAttribute('data-cut')).toBe('true');
      expect(row.className).toContain('mask-r-from-67%');
    } finally {
      if (origScrollWidth) Object.defineProperty(HTMLElement.prototype, 'scrollWidth', origScrollWidth);
      else delete (HTMLElement.prototype as { scrollWidth?: number }).scrollWidth;
      if (origClientWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origClientWidth);
      else delete (HTMLElement.prototype as { clientWidth?: number }).clientWidth;
    }
  });

  it('keeps working dots still under reduced motion or explicit still prop', () => {
    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={true}>
        <DotRow under={['g', 'g', 'd']} sessionId="ses_rm" />
      </MotionPreferenceContext.Provider>,
    );

    const reducedWorking = Array.from(container.querySelectorAll('[data-phase="go"]'));
    expect(reducedWorking).toHaveLength(2);
    for (const dot of reducedWorking) {
      expect(dot.className).not.toContain('live-dot-pulse');
    }

    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <DotRow under={['g', 'd']} sessionId="ses_still" still />
      </MotionPreferenceContext.Provider>,
    );
    const stillWorking = container.querySelector('[data-phase="go"]') as HTMLElement;
    expect(stillWorking.className).not.toContain('live-dot-pulse');
  });
});
