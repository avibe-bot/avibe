/** @vitest-environment jsdom */

import { useLayoutEffect, useRef } from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  BeforeCommit,
  HEAD_ATTRIBUTE,
  ITEM_KEY_ATTRIBUTE,
  REVEAL_ATTRIBUTE,
  SUMMARY_ATTRIBUTE,
  WORKING_ATTRIBUTE,
  useTranscriptMotion,
} from './transcriptMotion';

type FakeAnimationRecord = {
  target: HTMLElement;
  keyframes: Keyframe[];
  options: KeyframeAnimationOptions;
  animation: FakeAnimation;
};

class FakeAnimation {
  id = '';
  startTime: number | null = 0;
  currentTime: number | null = 0;
  playState: AnimationPlayState = 'running';
  readonly effect: {
    target: HTMLElement;
    getKeyframes: () => Keyframe[];
    getComputedTiming: () => { fill: FillMode; duration: number };
    getTiming: () => KeyframeAnimationOptions;
  };
  readonly finished: Promise<Animation>;
  private resolveFinished!: (value: Animation) => void;
  private rejectFinished!: (reason?: unknown) => void;
  private settled = false;

  constructor(
    target: HTMLElement,
    private readonly keyframes: Keyframe[],
    private readonly options: KeyframeAnimationOptions,
    private readonly registry: Map<HTMLElement, Set<FakeAnimation>>,
  ) {
    this.effect = {
      target,
      getKeyframes: () => this.keyframes,
      getComputedTiming: () => ({
        fill: this.options.fill ?? 'none',
        duration: Number(this.options.duration ?? 0),
      }),
      getTiming: () => this.options,
    };
    this.finished = new Promise<Animation>((resolve, reject) => {
      this.resolveFinished = resolve;
      this.rejectFinished = reject;
    });
    // Avoid unhandled rejections when animations are cancelled during cleanup or replacement.
    void this.finished.catch(() => {});
    const set = registry.get(target) ?? new Set<FakeAnimation>();
    set.add(this);
    registry.set(target, set);
  }

  finish() {
    if (this.settled) return;
    this.settled = true;
    this.playState = 'finished';
    this.currentTime = Number(this.options.duration ?? 0);
    this.resolveFinished(this as unknown as Animation);
  }

  cancel() {
    this.playState = 'idle';
    this.registry.get(this.effect.target)?.delete(this);
    if (!this.settled) {
      this.settled = true;
      this.rejectFinished(new DOMException('Animation cancelled', 'AbortError'));
    }
  }
}

function rect(top: number, height: number, width = 400): DOMRect {
  return {
    top,
    bottom: top + height,
    left: 0,
    right: width,
    width,
    height,
    x: 0,
    y: top,
    toJSON: () => ({}),
  };
}

describe('transcriptMotion clip-path disclosures', () => {
  let registry: Map<HTMLElement, Set<FakeAnimation>>;
  let records: FakeAnimationRecord[];
  let nowMs: number;
  let reducedMotion: boolean;
  const origAnimate = HTMLElement.prototype.animate;
  const origGetAnimations = HTMLElement.prototype.getAnimations;
  const origDocGetAnimations = document.getAnimations;
  const origMatchMedia = window.matchMedia;
  const origTimeline = Object.getOwnPropertyDescriptor(document, 'timeline');

  const setMotionTokens = () => {
    const root = document.documentElement.style;
    root.setProperty('--motion-duration-instant', '100ms');
    root.setProperty('--motion-duration-fast', '160ms');
    root.setProperty('--motion-duration-base', '240ms');
    root.setProperty('--motion-ease-enter', 'cubic-bezier(0.22, 1, 0.36, 1)');
    root.setProperty('--motion-ease-exit', 'cubic-bezier(0.4, 0, 1, 1)');
    root.setProperty('--motion-ease-move', 'cubic-bezier(0.32, 0.72, 0, 1)');
    root.setProperty('--motion-disclose-open-duration', '440ms');
    root.setProperty('--motion-disclose-close-duration', '350ms');
    root.setProperty('--motion-handover-duration', '240ms');
    root.setProperty('--motion-beat', '120ms');
    root.setProperty('--motion-offset', '8');
    root.setProperty('--motion-scale-enter', '0.96');
  };

  beforeEach(() => {
    registry = new Map();
    records = [];
    nowMs = 1000;
    reducedMotion = false;
    setMotionTokens();

    vi.spyOn(performance, 'now').mockImplementation(() => nowMs);
    Object.defineProperty(document, 'timeline', {
      configurable: true,
      get: () => ({ currentTime: nowMs }),
    });
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes('prefers-reduced-motion') ? reducedMotion : false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    HTMLElement.prototype.animate = function animate(keyframes, options) {
      const normalized = Array.isArray(keyframes) ? (keyframes as Keyframe[]) : [];
      const opts: KeyframeAnimationOptions = typeof options === 'number' ? { duration: options } : (options ?? {});
      const anim = new FakeAnimation(this, normalized, opts, registry);
      records.push({ target: this, keyframes: normalized, options: opts, animation: anim });
      return anim as unknown as Animation;
    };
    HTMLElement.prototype.getAnimations = function getAnimations() {
      return [...(registry.get(this) ?? [])] as unknown as Animation[];
    };
    document.getAnimations = () =>
      [...registry.values()].flatMap((set) => [...set]) as unknown as Animation[];
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    HTMLElement.prototype.animate = origAnimate;
    HTMLElement.prototype.getAnimations = origGetAnimations;
    document.getAnimations = origDocGetAnimations;
    window.matchMedia = origMatchMedia;
    if (origTimeline) Object.defineProperty(document, 'timeline', origTimeline);
    else delete (document as { timeline?: unknown }).timeline;
  });

  const clipRecordsFor = (el: HTMLElement) =>
    records.filter((record) => record.target === el && record.keyframes.some((frame) => 'clipPath' in frame));

  it('reveals and folds a single-node disclosure via clip-path without injecting any opaque curtain', async () => {
    let noteDisclosure!: (target: EventTarget) => void;

    function Harness({ open, closing = false, loading = false, panelHeight = 200 }: { open: boolean; closing?: boolean; loading?: boolean; panelHeight?: number }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(false);
      const motion = useTranscriptMotion({ scrollRef, columnRef, pinnedRef, sessionId: 's1' });
      noteDisclosure = motion.noteDisclosure;
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        scroller.getBoundingClientRect = () => rect(0, 800);
        column.getBoundingClientRect = () => rect(0, 600);
        const chip = column.querySelector<HTMLElement>('[data-transcript-key="activity:1"]')!;
        const after = column.querySelector<HTMLElement>('[data-message-id="m2"]')!;
        const panel = chip.querySelector<HTMLElement>(`[${REVEAL_ATTRIBUTE}]`);
        const summary = chip.querySelector<HTMLElement>(`[${SUMMARY_ATTRIBUTE}]`);
        const chipHeight = open || closing ? panelHeight : 28;
        chip.getBoundingClientRect = () => rect(40, chipHeight);
        if (panel) panel.getBoundingClientRect = () => rect(40, panelHeight);
        if (summary) summary.getBoundingClientRect = () => rect(40, 28);
        after.getBoundingClientRect = () => rect(40 + chipHeight + 12, 48);
        motion.afterCommit(() => false, false);
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div {...{ [ITEM_KEY_ATTRIBUTE]: 'activity:1' }}>
              {!open && !closing ? (
                <button type="button" aria-expanded="false">Pill</button>
              ) : (
                <>
                  <div {...{ [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>
                    <button type="button" aria-expanded={!closing}>Panel</button>
                    {loading && <div aria-busy="true">Skeleton</div>}
                  </div>
                  <span {...{ [SUMMARY_ATTRIBUTE]: '' }}>Pill copy</span>
                </>
              )}
            </div>
            <div data-message-id="m2">Next row</div>
          </div>
        </div>
      );
    }

    const { container, rerender } = render(<Harness open={false} />);
    const toggle = container.querySelector<HTMLElement>('button[aria-expanded="false"]')!;
    noteDisclosure(toggle);
    rerender(<Harness open loading panelHeight={200} />);

    // Zero legacy curtain nodes are injected into the DOM.
    expect(container.querySelector('[data-transcript-curtain]')).toBeNull();
    expect(container.querySelector('[data-transcript-curtain-clip]')).toBeNull();

    const panel = container.querySelector<HTMLElement>(`[${REVEAL_ATTRIBUTE}]`)!;
    const afterRow = container.querySelector<HTMLElement>('[data-message-id="m2"]')!;
    const openClips = clipRecordsFor(panel);
    expect(openClips).toHaveLength(1);
    // Opens from pill height (28px -> bottom inset 172px) to full height + 8px pad (-8px),
    // preserving top (-16px) and horizontal (-24px) bleeds.
    expect(openClips[0].keyframes[0].clipPath).toBe('inset(-16px -24px 172px -24px)');
    expect(openClips[0].keyframes[1].clipPath).toBe('inset(-16px -24px -8px -24px)');
    // Rows below animate `--transcript-disclose-y` via `translate` so they stay on the same
    // `document.timeline.currentTime` frame clock as `clipPath` in WebKit.
    expect(afterRow.style.translate).toBe('0 var(--transcript-disclose-y, 0px)');
    const rowMove = records.find((record) => record.target === afterRow && record.keyframes.some((frame) => '--transcript-disclose-y' in frame));
    expect(rowMove).toBeDefined();
    expect(rowMove!.keyframes[0]['--transcript-disclose-y']).toBe('-172px');
    expect(rowMove!.keyframes.at(-1)?.['--transcript-disclose-y']).toBe('0px');

    // Late loading growth (resettle) extends the clip edge smoothly without injecting a curtain.
    nowMs = 1150;
    rerender(<Harness open loading={false} panelHeight={280} />);
    expect(container.querySelector('[data-transcript-curtain]')).toBeNull();
    const resettledClips = clipRecordsFor(panel);
    expect(resettledClips.length).toBe(2);
    expect(openClips[0].animation.playState).toBe('idle');
    expect(resettledClips[1].keyframes.at(-1)?.clipPath).toBe('inset(-16px -24px -8px -24px)');

    // Once the opening clip and row move finish, both clean up cleanly to rest.
    nowMs = 2000;
    await act(async () => {
      resettledClips[1].animation.finish();
      const latestRowMove = records.filter((record) => record.target === afterRow && record.keyframes.some((frame) => '--transcript-disclose-y' in frame)).at(-1)!;
      latestRowMove.animation.finish();
      await Promise.resolve();
    });
    expect(resettledClips[1].animation.playState).toBe('idle');
    expect(afterRow.style.translate).toBe('');

    // Closing folds the panel back to the pill's height (28px -> bottom inset 252px) and holds until unmount.
    rerender(<Harness open={false} closing panelHeight={280} />);
    expect(container.querySelector('[data-transcript-curtain]')).toBeNull();
    const closeClip = clipRecordsFor(panel).at(-1)!;
    expect(closeClip.keyframes[0].clipPath).toBe('inset(-16px -24px -8px -24px)');
    expect(closeClip.keyframes[1].clipPath).toBe('inset(-16px -24px 252px -24px)');
    expect(closeClip.options.fill).toBe('both');

    // Unmounting the panel after closing completes cleans up the held clip animation.
    rerender(<Harness open={false} closing={false} panelHeight={280} />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(closeClip.animation.playState).toBe('idle');
  });

  it('clips multi-node Harness groups across members and collapse bar, and turns mid-flight without snapping', async () => {
    let noteDisclosure!: (target: EventTarget) => void;

    function GroupHarness({ open, closing = false }: { open: boolean; closing?: boolean }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(false);
      const motion = useTranscriptMotion({ scrollRef, columnRef, pinnedRef, sessionId: 's2' });
      noteDisclosure = motion.noteDisclosure;
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        scroller.getBoundingClientRect = () => rect(0, 800);
        column.getBoundingClientRect = () => rect(0, 800);
        const head = column.querySelector<HTMLElement>('[data-harness-group="g1"]')!;
        const after = column.querySelector<HTMLElement>('[data-message-id="after"]')!;
        const summary = head.querySelector<HTMLElement>(`[${SUMMARY_ATTRIBUTE}]`);
        if (open || closing) {
          head.getBoundingClientRect = () => rect(20, 24);
          if (summary) summary.getBoundingClientRect = () => rect(20, 76);
          const m1 = column.querySelector<HTMLElement>('[data-transcript-key="harness-member:h1"]')!;
          const m2 = column.querySelector<HTMLElement>('[data-transcript-key="harness-member:h2"]')!;
          const collapse = column.querySelector<HTMLElement>('[data-transcript-key="harness-collapse:g1"]')!;
          m1.getBoundingClientRect = () => rect(56, 60);
          m2.getBoundingClientRect = () => rect(128, 60);
          collapse.getBoundingClientRect = () => rect(200, 24);
          after.getBoundingClientRect = () => rect(236, 40);
        } else {
          head.getBoundingClientRect = () => rect(20, 76);
          after.getBoundingClientRect = () => rect(108, 40);
        }
        motion.afterCommit(() => false, false);
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div data-harness-group="g1" data-harness-members="h1 h2">
              <button type="button" aria-expanded={open && !closing}>Group</button>
              {(open || closing) && <span {...{ [SUMMARY_ATTRIBUTE]: '' }}>Folded</span>}
            </div>
            {(open || closing) && (
              <>
                <div {...{ [ITEM_KEY_ATTRIBUTE]: 'harness-member:h1', [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>M1</div>
                <div {...{ [ITEM_KEY_ATTRIBUTE]: 'harness-member:h2', [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>M2</div>
                <div {...{ [ITEM_KEY_ATTRIBUTE]: 'harness-collapse:g1', [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>Collapse</div>
              </>
            )}
            <div data-message-id="after">After</div>
          </div>
        </div>
      );
    }

    const { container, rerender } = render(<GroupHarness open={false} />);
    noteDisclosure(container.querySelector('button[aria-expanded="false"]')!);
    rerender(<GroupHarness open />);

    const m1 = container.querySelector<HTMLElement>('[data-transcript-key="harness-member:h1"]')!;
    const m2 = container.querySelector<HTMLElement>('[data-transcript-key="harness-member:h2"]')!;
    const collapse = container.querySelector<HTMLElement>('[data-transcript-key="harness-collapse:g1"]')!;
    expect(container.querySelector('[data-transcript-curtain]')).toBeNull();

    // Every opened node receives a sampled clipPath animation ending fully revealed (-8px bottom inset).
    for (const node of [m1, m2, collapse]) {
      const clips = clipRecordsFor(node);
      expect(clips).toHaveLength(1);
      expect(clips[0].keyframes.at(-1)?.clipPath).toBe('inset(-16px -24px -8px -24px)');
    }
    // Second member starts fully clipped above its -16px top bleed (height 60 + 16 = 76px).
    expect(clipRecordsFor(m2)[0].keyframes[0].clipPath).toBe('inset(-16px -24px 76px -24px)');

    // Mid-flight reversal: close 100ms into opening; the fold starts from the current drawn edge
    // (shorter than full 350ms duration) rather than snapping to fully open first.
    nowMs = 1100;
    rerender(<GroupHarness open={false} closing />);
    const foldClip = clipRecordsFor(m2).at(-1)!;
    expect(Number(foldClip.options.duration)).toBeLessThan(350);
    expect(foldClip.keyframes.at(-1)?.clipPath).toBe('inset(-16px -24px 76px -24px)');
  });

  it('keeps newly inserted Harness group members in DOM document order so the group folds as one contiguous run', () => {
    let noteDisclosure!: (target: EventTarget) => void;

    function GrowingGroupHarness({ open, closing = false, extraMember = false }: { open: boolean; closing?: boolean; extraMember?: boolean }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(false);
      const motion = useTranscriptMotion({ scrollRef, columnRef, pinnedRef, sessionId: 's-grow' });
      noteDisclosure = motion.noteDisclosure;
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        scroller.getBoundingClientRect = () => rect(0, 800);
        column.getBoundingClientRect = () => rect(0, 900);
        const head = column.querySelector<HTMLElement>('[data-harness-group="g-grow"]')!;
        const after = column.querySelector<HTMLElement>('[data-message-id="after"]')!;
        head.getBoundingClientRect = () => rect(40, 36);
        let y = 88;
        for (const key of ['harness-member:h1', 'harness-member:h2', 'harness-member:h3', 'harness-collapse:g-grow']) {
          const el = column.querySelector<HTMLElement>(`[data-transcript-key="${key}"]`);
          if (!el) continue;
          const height = key.startsWith('harness-collapse:') ? 32 : 60;
          const top = y;
          el.getBoundingClientRect = () => rect(top, height);
          y += height + 12;
        }
        const afterTop = open || closing ? y : 88;
        after.getBoundingClientRect = () => rect(afterTop, 48);
        motion.afterCommit(() => false, false);
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div data-harness-group="g-grow" data-harness-members={extraMember ? 'h1 h2 h3' : 'h1 h2'}>
              <button type="button" aria-expanded={open && !closing}>Group</button>
              {(open || closing) && <span {...{ [SUMMARY_ATTRIBUTE]: '' }}>Folded</span>}
            </div>
            {(open || closing) && (
              <>
                <div {...{ [ITEM_KEY_ATTRIBUTE]: 'harness-member:h1', [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>M1</div>
                <div {...{ [ITEM_KEY_ATTRIBUTE]: 'harness-member:h2', [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>M2</div>
                {extraMember && (
                  <div {...{ [ITEM_KEY_ATTRIBUTE]: 'harness-member:h3', [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>M3</div>
                )}
                <div {...{ [ITEM_KEY_ATTRIBUTE]: 'harness-collapse:g-grow', [REVEAL_ATTRIBUTE]: '' }} aria-hidden={closing || undefined}>Collapse</div>
              </>
            )}
            <div data-message-id="after">After</div>
          </div>
        </div>
      );
    }

    const { container, rerender } = render(<GrowingGroupHarness open={false} />);
    noteDisclosure(container.querySelector('button[aria-expanded="false"]')!);
    rerender(<GrowingGroupHarness open />);
    // Insert a new member `h3` before the already-tracked collapse bar while open.
    nowMs = 1500;
    rerender(<GrowingGroupHarness open extraMember />);
    records.length = 0;

    // Closing must fold [h1, h2, h3, collapse] as one single contiguous run — so
    // `after` receives only one disclosure translate animation (not two split runs).
    nowMs = 2000;
    rerender(<GrowingGroupHarness open={false} closing extraMember />);
    const afterRow = container.querySelector<HTMLElement>('[data-message-id="after"]')!;
    const h3 = container.querySelector<HTMLElement>('[data-transcript-key="harness-member:h3"]')!;
    const collapse = container.querySelector<HTMLElement>('[data-transcript-key="harness-collapse:g-grow"]')!;
    expect(clipRecordsFor(h3)).toHaveLength(1);
    expect(clipRecordsFor(collapse)).toHaveLength(1);
    expect(
      records.filter((record) => record.target === afterRow && record.keyframes.some((frame) => '--transcript-disclose-y' in frame)),
    ).toHaveLength(1);
  });

  it('skips clip-path animation under prefers-reduced-motion: reduce', () => {
    reducedMotion = true;
    let noteDisclosure!: (target: EventTarget) => void;

    function ReducedHarness({ open }: { open: boolean }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(false);
      const motion = useTranscriptMotion({ scrollRef, columnRef, pinnedRef, sessionId: 's3' });
      noteDisclosure = motion.noteDisclosure;
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        scroller.getBoundingClientRect = () => rect(0, 800);
        column.getBoundingClientRect = () => rect(0, 600);
        const chip = column.querySelector<HTMLElement>('[data-transcript-key="activity:r"]')!;
        const panel = chip.querySelector<HTMLElement>(`[${REVEAL_ATTRIBUTE}]`);
        chip.getBoundingClientRect = () => rect(40, open ? 200 : 28);
        if (panel) panel.getBoundingClientRect = () => rect(40, 200);
        motion.afterCommit(() => false, false);
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div {...{ [ITEM_KEY_ATTRIBUTE]: 'activity:r' }}>
              {!open ? (
                <button type="button" aria-expanded="false">Pill</button>
              ) : (
                <div {...{ [REVEAL_ATTRIBUTE]: '' }}>Panel</div>
              )}
            </div>
          </div>
        </div>
      );
    }

    const { container, rerender } = render(<ReducedHarness open={false} />);
    noteDisclosure(container.querySelector('button[aria-expanded="false"]')!);
    rerender(<ReducedHarness open />);

    const panel = container.querySelector<HTMLElement>(`[${REVEAL_ATTRIBUTE}]`)!;
    expect(clipRecordsFor(panel)).toHaveLength(0);
    expect(container.querySelector('[data-transcript-curtain]')).toBeNull();
    // Opacity fade still runs under reduced motion.
    expect(records.some((record) => record.target === panel && record.keyframes.some((frame) => 'opacity' in frame))).toBe(true);
  });

  it('fades working bubble in place (fast, exit) before gliding (350ms, move) when leaving alone, also with switch off', () => {
    function WorkingLeaveHarness({
      working,
      replyIds = [],
      rowTop,
    }: {
      working: boolean;
      replyIds?: string[];
      rowTop: number;
    }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(true);
      const workingRef = useRef<HTMLDivElement>(null);
      const motion = useTranscriptMotion({
        scrollRef,
        columnRef,
        pinnedRef,
        sessionId: 's-dots',
        reviseLatestEnabled: false,
      });
      useLayoutEffect(() => {
        const node = workingRef.current;
        if (!working || !node) return undefined;
        return () => motion.depart(node, 'working');
      }, [working, motion]);
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
        scroller.getBoundingClientRect = () => rect(0, 600);
        column.getBoundingClientRect = () => rect(0, 600);
        const rows = column.querySelectorAll<HTMLElement>('[data-message-id]');
        rows.forEach((row, index) => {
          row.getBoundingClientRect = () => rect(rowTop + index * 80, 80);
        });
        motion.afterCommit(() => true, false);
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div data-message-id="m0">Previous reply</div>
            {replyIds.map((id) => (
              <div key={id} data-message-id={id}>
                <div {...{ [HEAD_ATTRIBUTE]: '' }}>Bot</div>
                <div>New reply {id}</div>
              </div>
            ))}
            {working ? (
              <div ref={workingRef} {...{ [WORKING_ATTRIBUTE]: '' }}>
                <div {...{ [HEAD_ATTRIBUTE]: '' }}>Bot</div>
                <div>...</div>
              </div>
            ) : null}
          </div>
        </div>
      );
    }

    const { rerender } = render(<WorkingLeaveHarness working rowTop={400} />);
    records.length = 0;

    // 1. Working bubble leaves alone (e.g. after Stop or silent Turn end): row shifts down by 56px.
    rerender(<WorkingLeaveHarness working={false} rowTop={456} />);

    const fadeRec = records.find((r) => r.keyframes.some((k) => 'opacity' in k) && r.options.duration === 160);
    expect(fadeRec).toBeDefined();
    expect(fadeRec!.options.easing).toBe('cubic-bezier(0.4, 0, 1, 1)');

    const glideRec = records.find((r) => r.animation.id === 'transcript-glide');
    expect(glideRec).toBeDefined();
    expect(glideRec!.options.duration).toBe(350);
    expect(glideRec!.options.easing).toBe('cubic-bezier(0.32, 0.72, 0, 1)');
    expect(glideRec!.options.fill).toBe('backwards');
    // Glide waits until the fade is down to 10% (about 145 ms into 160 ms exit curve).
    const clearAt = Number(glideRec!.options.delay ?? 0);
    expect(clearAt).toBeGreaterThan(130);
    expect(clearAt).toBeLessThan(160);

    // 2. A reply arrives in between (at 60 ms into the fade): cancels delayed glide, takes over from remaining fade.
    fadeRec!.animation.currentTime = 60;
    records.length = 0;
    rerender(<WorkingLeaveHarness working={false} replyIds={['m1']} rowTop={336} />);

    expect(glideRec!.animation.playState).toBe('idle');
    const takeoverGlide = records.find((r) => r.animation.id === 'transcript-glide');
    expect(takeoverGlide).toBeDefined();
    expect(Number(takeoverGlide!.options.delay ?? 0)).toBe(0);

    const replyFade = records.find(
      (r) => r.target.getAttribute('data-message-id') === 'm1' && r.keyframes.some((k) => 'opacity' in k),
    );
    expect(replyFade).toBeDefined();
    expect(Number(replyFade!.options.delay ?? 0)).toBeCloseTo(clearAt - 60, 1);

    // 3. When a reply takes the working bubble's place in the SAME commit: unchanged (100 ms instant fade, 0 glide delay).
    nowMs = 2000;
    rerender(<WorkingLeaveHarness working replyIds={['m1']} rowTop={280} />);
    nowMs = 3000;
    records.length = 0;
    rerender(<WorkingLeaveHarness working={false} replyIds={['m1', 'm2']} rowTop={220} />);
    const sameCommitFade = records.find((r) => r.keyframes.some((k) => 'opacity' in k) && r.options.duration === 100);
    expect(sameCommitFade).toBeDefined();
    const sameCommitGlide = records.find((r) => r.animation.id === 'transcript-glide');
    expect(sameCommitGlide).toBeDefined();
    expect(Number(sameCommitGlide!.options.delay ?? 0)).toBe(0);
  });

  it('keeps pinned glide for a growing row with no new item (streamed growth), while skipping glide for a read-raised revision', () => {
    function GrowingRowHarness({
      reviseLatest,
      rowTop,
      revision,
      isLiveRev = false,
    }: {
      reviseLatest: boolean;
      rowTop: number;
      revision?: number;
      isLiveRev?: boolean;
    }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(true);
      const motion = useTranscriptMotion({
        scrollRef,
        columnRef,
        pinnedRef,
        sessionId: 's-grow',
        reviseLatestEnabled: reviseLatest,
      });
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
        scroller.getBoundingClientRect = () => rect(0, 600);
        column.getBoundingClientRect = () => rect(0, 600);
        const row = column.querySelector<HTMLElement>('[data-message-id="m1"]');
        if (row) row.getBoundingClientRect = () => rect(rowTop, 100);
        motion.afterCommit(
          () => true,
          false,
          (_id, rev) => isLiveRev && rev === revision,
        );
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div data-message-id="m1" data-message-revision={revision}>
              Streaming or revised row
            </div>
          </div>
        </div>
      );
    }

    // 1. Switch OFF: existing row grows (no new item arrived) -> MUST still glide (M3).
    const viewOff = render(<GrowingRowHarness reviseLatest={false} rowTop={400} />);
    records.length = 0;
    viewOff.rerender(<GrowingRowHarness reviseLatest={false} rowTop={340} />);
    expect(records.some((r) => r.animation.id === 'transcript-glide')).toBe(true);
    viewOff.unmount();

    // 2. Switch ON: same-revision streamed growth (no new item) -> MUST still glide (M3).
    const viewOn = render(<GrowingRowHarness reviseLatest rowTop={400} revision={1} />);
    records.length = 0;
    viewOn.rerender(<GrowingRowHarness reviseLatest rowTop={340} revision={1} />);
    expect(records.some((r) => r.animation.id === 'transcript-glide')).toBe(true);

    // 3. Switch ON: revision raised by a READ (isLiveRev=false) -> MUST NOT glide.
    nowMs = 2000;
    records.length = 0;
    viewOn.rerender(<GrowingRowHarness reviseLatest rowTop={280} revision={2} isLiveRev={false} />);
    expect(records.some((r) => r.animation.id === 'transcript-glide')).toBe(false);
    viewOn.unmount();
  });

  it('(P2-2) does not delay glide when working dots leave while a column glide is already running', () => {
    function DotsDuringGlideHarness({
      working,
      replyIds = [],
      rowTop,
    }: {
      working: boolean;
      replyIds?: string[];
      rowTop: number;
    }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(true);
      const workingRef = useRef<HTMLDivElement>(null);
      const motion = useTranscriptMotion({
        scrollRef,
        columnRef,
        pinnedRef,
        sessionId: 's-dots-mid-glide',
        reviseLatestEnabled: false,
      });
      useLayoutEffect(() => {
        const node = workingRef.current;
        if (!working || !node) return undefined;
        return () => motion.depart(node, 'working');
      }, [working, motion]);
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
        scroller.getBoundingClientRect = () => rect(0, 600);
        column.getBoundingClientRect = () => rect(0, 600);
        const rows = column.querySelectorAll<HTMLElement>('[data-message-id]');
        rows.forEach((row, index) => {
          row.getBoundingClientRect = () => rect(rowTop + index * 80, 80);
        });
        motion.afterCommit(() => true, false);
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div data-message-id="m0">Previous</div>
            {replyIds.map((id) => (
              <div key={id} data-message-id={id}>Reply {id}</div>
            ))}
            {working ? (
              <div ref={workingRef} {...{ [WORKING_ATTRIBUTE]: '' }}>
                <div {...{ [HEAD_ATTRIBUTE]: '' }}>Bot</div>
                <div>...</div>
              </div>
            ) : null}
          </div>
        </div>
      );
    }

    const { rerender } = render(<DotsDuringGlideHarness working rowTop={400} />);
    records.length = 0;

    // 1. A reply arrives while dots are still shown -> column starts gliding up immediately.
    rerender(<DotsDuringGlideHarness working replyIds={['m1']} rowTop={320} />);
    const replyGlide = records.find((r) => r.animation.id === 'transcript-glide');
    expect(replyGlide).toBeDefined();
    expect(replyGlide!.animation.playState).toBe('running');

    // 2. Turn ends in the next commit while that glide is STILL running: dots leave alone,
    //    but MUST NOT pause the running glide for 150 ms -> replacing glide starts with delay 0.
    records.length = 0;
    rerender(<DotsDuringGlideHarness working={false} replyIds={['m1']} rowTop={376} />);
    const replacingGlide = records.find((r) => r.animation.id === 'transcript-glide');
    expect(replacingGlide).toBeDefined();
    expect(Number(replacingGlide!.options.delay ?? 0)).toBe(0);
  });

  it('freezes departing working dots at their live opacity and transform so the ghost does not restart their pulse', () => {
    function DotsFreezeHarness({ working }: { working: boolean }) {
      const scrollRef = useRef<HTMLDivElement>(null);
      const columnRef = useRef<HTMLDivElement>(null);
      const pinnedRef = useRef(true);
      const workingRef = useRef<HTMLDivElement>(null);
      const motion = useTranscriptMotion({
        scrollRef,
        columnRef,
        pinnedRef,
        sessionId: 's-dots-freeze',
      });
      useLayoutEffect(() => {
        const node = workingRef.current;
        if (!working || !node) return undefined;
        return () => motion.depart(node, 'working');
      }, [working, motion]);
      useLayoutEffect(() => {
        const scroller = scrollRef.current;
        const column = columnRef.current;
        if (!scroller || !column) return;
        Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
        scroller.getBoundingClientRect = () => rect(0, 600);
        column.getBoundingClientRect = () => rect(0, 600);
        motion.afterCommit(() => true, false);
      });
      return (
        <div ref={scrollRef}>
          <div ref={columnRef}>
            <BeforeCommit onBefore={motion.capture} />
            <div data-message-id="m0">Previous</div>
            {working ? (
              <div ref={workingRef} {...{ [WORKING_ATTRIBUTE]: '' }}>
                <div {...{ [HEAD_ATTRIBUTE]: '' }}>Bot</div>
                <div>
                  <span className="vr-typing-dot" style={{ opacity: '0.85', transform: 'translateY(-1.5px)' }} />
                  <span className="vr-typing-dot" style={{ opacity: '0.4', transform: 'translateY(-0.5px)' }} />
                  <span className="vr-typing-dot" style={{ opacity: '0.25', transform: 'translateY(0px)' }} />
                </div>
              </div>
            ) : null}
          </div>
        </div>
      );
    }

    const { container, rerender } = render(<DotsFreezeHarness working />);
    rerender(<DotsFreezeHarness working={false} />);

    const ghostDots = Array.from(container.querySelectorAll<HTMLElement>('.vr-typing-dot'));
    expect(ghostDots).toHaveLength(3);
    expect(ghostDots.map((d) => d.style.animation)).toEqual(['none', 'none', 'none']);
    expect(ghostDots.map((d) => d.style.opacity)).toEqual(['0.85', '0.4', '0.25']);
    expect(ghostDots.map((d) => d.style.transform)).toEqual([
      'translateY(-1.5px)',
      'translateY(-0.5px)',
      'translateY(0px)',
    ]);
  });

  it('clears will-change: transform and inline transform on the column when a swap glide takes over an ordinary glide and finishes', async () => {
    vi.stubGlobal('CSS', { escape: (s: string) => s });
    try {
      const pendingLiveRevs = new Map<string, number>();

      function GlideTakeoverHarness({
        hasReply,
        replyRev,
        rowTop,
        replyHeight,
      }: {
        hasReply: boolean;
        replyRev: number;
        rowTop: number;
        replyHeight: number;
      }) {
        const scrollRef = useRef<HTMLDivElement>(null);
        const columnRef = useRef<HTMLDivElement>(null);
        const pinnedRef = useRef(true);
        const motion = useTranscriptMotion({
          scrollRef,
          columnRef,
          pinnedRef,
          sessionId: 's-glide-takeover',
          reviseLatestEnabled: true,
          getPendingLiveRevisions: () => pendingLiveRevs,
        });
        useLayoutEffect(() => {
          const scroller = scrollRef.current;
          const column = columnRef.current;
          if (!scroller || !column) return;
          Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
          scroller.getBoundingClientRect = () => rect(0, 600);
          column.getBoundingClientRect = () => rect(0, 600);
          const m0 = column.querySelector<HTMLElement>('[data-message-id="m0"]');
          if (m0) m0.getBoundingClientRect = () => rect(rowTop, 80);
          const m1 = column.querySelector<HTMLElement>('[data-message-id="m1"]');
          if (m1) {
            m1.getBoundingClientRect = () => rect(rowTop + 90, replyHeight);
            const bubble = m1.querySelector<HTMLElement>('[data-message-bubble]');
            if (bubble) bubble.getBoundingClientRect = () => rect(rowTop + 90, replyHeight, 300);
            const block = m1.querySelector<HTMLElement>('[data-rev-block-key]');
            if (block) block.getBoundingClientRect = () => rect(rowTop + 100, replyHeight - 20, 280);
          }
          motion.afterCommit(
            () => true,
            false,
            (id, rev) => pendingLiveRevs.get(id) === rev,
          );
        });
        return (
          <div ref={scrollRef}>
            <div ref={columnRef} data-testid="col">
              <BeforeCommit onBefore={motion.capture} />
              <div data-message-id="m0">Previous</div>
              {hasReply ? (
                <div data-message-id="m1" data-message-revision={replyRev}>
                  <div data-message-bubble="">
                    <div className="vr-markdown">
                      <p data-rev-block-key={replyRev === 1 ? 'rb-0' : 'rb-1'}>
                        {replyRev === 1 ? 'v1' : 'v2 taller'}
                      </p>
                    </div>
                  </div>
                </div>
              ) : null}
            </div>
          </div>
        );
      }

      const { container, rerender } = render(
        <GlideTakeoverHarness hasReply={false} replyRev={1} rowTop={420} replyHeight={80} />,
      );
      const column = container.querySelector<HTMLElement>('[data-testid="col"]')!;
      records.length = 0;

      // 1. Live reply arrives -> starts an ordinary glide setting `will-change: transform`.
      rerender(<GlideTakeoverHarness hasReply replyRev={1} rowTop={330} replyHeight={80} />);
      const ordinaryGlide = records.find((r) => r.animation.id === 'transcript-glide');
      expect(ordinaryGlide).toBeDefined();
      expect(column.style.willChange).toBe('transform');

      // 2. While that ordinary glide is still running, a live rewrite swap takes over the column glide.
      records.length = 0;
      pendingLiveRevs.set('m1', 2);
      rerender(<GlideTakeoverHarness hasReply replyRev={2} rowTop={270} replyHeight={140} />);
      pendingLiveRevs.clear();

      expect(ordinaryGlide!.animation.playState).toBe('idle');
      expect(column.style.willChange).toBe('');
      const swapGlide = records.find((r) => r.animation.id === 'transcript-glide');
      expect(swapGlide).toBeDefined();
      expect(swapGlide!.keyframes.some((frame) => '--transcript-rewrite-y' in frame)).toBe(true);
      expect(column.style.transform).toBe('translateY(var(--transcript-rewrite-y, 0px))');

      // 3. Swap glide finishes -> nothing left on the column (`will-change` and `transform` both empty).
      swapGlide!.animation.finish();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(column.style.willChange).toBe('');
      expect(column.style.transform).toBe('');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('strips live bubble/status marks and removes a withdrawn "Not delivered yet" ghost even when its Web Animation never finishes', async () => {
    vi.useFakeTimers();
    try {
      function WithdrawnPendingHarness({
        pendingText,
        working,
        enteredText,
      }: {
        pendingText: string | null;
        working: boolean;
        enteredText?: string | null;
      }) {
        const scrollRef = useRef<HTMLDivElement>(null);
        const columnRef = useRef<HTMLDivElement>(null);
        const pinnedRef = useRef(true);
        const pendingRef = useRef<HTMLDivElement>(null);
        const workingRef = useRef<HTMLDivElement>(null);
        const motion = useTranscriptMotion({
          scrollRef,
          columnRef,
          pinnedRef,
          sessionId: 's-stalled-ghost',
        });
        useLayoutEffect(() => {
          const node = pendingRef.current;
          if (!pendingText || !node) return undefined;
          return () => motion.depart(node, 'withdrawn');
        }, [pendingText, motion]);
        useLayoutEffect(() => {
          const node = workingRef.current;
          if (!working || !node) return undefined;
          return () => motion.depart(node, 'working');
        }, [working, motion]);
        useLayoutEffect(() => {
          const scroller = scrollRef.current;
          const column = columnRef.current;
          if (!scroller || !column) return;
          Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
          scroller.getBoundingClientRect = () => rect(0, 600);
          column.getBoundingClientRect = () => rect(0, 600);
          motion.afterCommit(() => true, false);
        });
        return (
          <div ref={scrollRef}>
            <div ref={columnRef}>
              <BeforeCommit onBefore={motion.capture} />
              <div data-message-id="m0">Previous</div>
              {pendingText ? (
                <div ref={pendingRef} data-message-id="c1" data-transcript-side="end">
                  <div data-own-bubble="">{pendingText}</div>
                  <span data-undelivered="" role="status">Not delivered yet</span>
                </div>
              ) : null}
              {enteredText ? (
                <div data-message-id="m-entered">{enteredText}</div>
              ) : null}
              {working ? (
                <div ref={workingRef} {...{ [WORKING_ATTRIBUTE]: '' }}>
                  <div {...{ [HEAD_ATTRIBUTE]: '' }}>Bot</div>
                  <div>...</div>
                </div>
              ) : null}
            </div>
          </div>
        );
      }

      const { container, rerender } = render(
        <WithdrawnPendingHarness pendingText="spoken 503 words" working />,
      );
      records.length = 0;

      // Pending row and working bubble both leave (e.g. POST returned 503), while a later row enters.
      // Simulate a browser engine whose Web Animations never fire `finished` (never calling finish()).
      rerender(<WithdrawnPendingHarness pendingText={null} working={false} enteredText="Interrupted notice" />);

      // Even while the ghost exists, it must not masquerade as a live own bubble or undelivered status.
      expect(container.querySelectorAll('[data-own-bubble]')).toHaveLength(0);
      expect(container.querySelectorAll('[data-undelivered]')).toHaveLength(0);
      expect(container.querySelectorAll('[role="status"]')).toHaveLength(0);

      // After the bounded fallback window elapses without `animation.finished`, both departed ghosts
      // are cleaned up from the DOM and the entering row's stalled opacity animation is cancelled.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000);
      });
      expect(container.textContent).not.toContain('spoken 503 words');
      expect(container.textContent).not.toContain('Not delivered yet');
      expect(container.querySelectorAll('[data-transcript-ghost]')).toHaveLength(0);
      const enterFade = records.find(
        (r) => r.target.getAttribute('data-message-id') === 'm-entered'
          && r.keyframes.some((frame) => 'opacity' in frame),
      );
      expect(enterFade).toBeDefined();
      expect(enterFade!.animation.playState).toBe('idle');
    } finally {
      vi.useRealTimers();
    }
  });
});
