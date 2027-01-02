/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { cleanup, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { VoiceCard } from './VoiceCard';
import { VoiceArcOverlay } from './VoiceArcOverlay';
import { fallbackVoiceArc } from './voiceArc';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const card = (text: string, reason: 'dropped' | 'failed' | 'system') => render(
  <I18nextProvider i18n={i18n}>
    <VoiceCard to={{ name: 'Vibey' }} phase="interrupted" text={text} seconds={142} reason={reason} />
  </I18nextProvider>,
);

afterEach(cleanup);

describe('VoiceCard', () => {
  it.each(['dropped', 'failed', 'system'] as const)(
    'never points at words above when a %s take has none',
    (reason) => {
      card('', reason);
      expect(screen.getByText(en.voice.noText)).toBeTruthy();
      expect(screen.queryByText(en.pet.voice.listening)).toBeNull();
      expect(screen.queryByText(/above/)).toBeNull();
      expect(screen.getByText(en.voice.interrupted[`${reason}Empty`])).toBeTruthy();
    },
  );

  it('points at the words it shows', () => {
    card('帮我看一下发布', 'dropped');
    expect(screen.getByText('帮我看一下发布')).toBeTruthy();
    expect(screen.getByText(en.voice.interrupted.dropped)).toBeTruthy();
  });

  it('shows starting words and starting meter in starting, armed-starting, and locked-starting states without changing card layout', async () => {
    const renderCard = (phase: 'starting' | 'listening' | 'armed' | 'locked', starting = false) => (
      <I18nextProvider i18n={i18n}>
        <VoiceCard to={{ name: 'Vibey' }} phase={phase} seconds={0} starting={starting} />
      </I18nextProvider>
    );
    const { container, rerender } = render(renderCard('starting'));
    expect(screen.getByText('Starting the microphone…')).toBeTruthy();
    expect(screen.queryByText(en.pet.voice.listening)).toBeNull();
    const startingCardClass = (container.querySelector('.rounded-3xl') as HTMLElement).className;
    const startingMeter = container.querySelector('[data-voice-meter="starting"]');
    expect(startingMeter).toBeTruthy();

    // Sliding onto Cancel while starting keeps the starting copy (never swaps to Listening…).
    rerender(renderCard('armed', true));
    expect(screen.getByText('Starting the microphone…')).toBeTruthy();
    expect(screen.queryByText(en.pet.voice.listening)).toBeNull();
    expect(container.querySelector('[data-voice-meter="armed"]')).toBeTruthy();

    rerender(renderCard('listening'));
    expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
    expect(screen.queryByText('Starting the microphone…')).toBeNull();
    expect((container.querySelector('.rounded-3xl') as HTMLElement).className).toBe(startingCardClass);
    expect(container.querySelector('[data-voice-meter="live"]')).toBeTruthy();

    // Locked while still starting keeps the starting words and animation until live arrives.
    rerender(renderCard('locked', true));
    expect(screen.getByText('Starting the microphone…')).toBeTruthy();
    expect(container.querySelector('[data-voice-meter="starting"]')).toBeTruthy();

    await i18n.changeLanguage('zh');
    try {
      rerender(renderCard('starting'));
      expect(screen.getByText('正在开麦…')).toBeTruthy();
    } finally {
      await i18n.changeLanguage('en');
    }
  });

  it('shows hintCancel while starting, hides the locked send hint until live including at 4:30, and keeps the held 5 s hint (Rules 5 & 14)', () => {
    const geo = fallbackVoiceArc('composer', { left: 0, top: 0, right: 390, bottom: 844, width: 390, height: 844 });
    const renderOverlay = (
      phase: 'starting' | 'listening' | 'locked',
      starting: boolean,
      awaitingLive: boolean,
      seconds = 0,
      captureState: 'live' | 'no_sound' = 'live',
    ) => (
      <I18nextProvider i18n={i18n}>
        <VoiceArcOverlay
          geo={geo}
          phase={phase}
          over="home"
          pointer="touch"
          seconds={seconds}
          heard={false}
          starting={starting}
          awaitingLive={awaitingLive}
          card={<VoiceCard to={{ name: 'Vibey' }} phase={phase} seconds={seconds} starting={starting} captureState={captureState} />}
        />
      </I18nextProvider>
    );

    const { rerender } = render(renderOverlay('starting', true, true));
    expect(screen.getByText(en.voice.hintCancel)).toBeTruthy();
    expect(screen.queryByText(en.voice.hintHome)).toBeNull();

    // Locked before live (both before and after 300 ms): no send hint pill at all.
    rerender(renderOverlay('locked', false, true));
    expect(document.querySelector('[data-voice-hint]')).toBeNull();
    rerender(renderOverlay('locked', true, true));
    expect(document.querySelector('[data-voice-hint]')).toBeNull();

    // Locked at 5 s without sound (drawing 4e): still no send hint pill.
    rerender(renderOverlay('locked', false, true, 5, 'no_sound'));
    expect(screen.getByText(en.voice.noSoundNow)).toBeTruthy();
    expect(document.querySelector('[data-voice-hint]')).toBeNull();

    // Locked at 4:30 without sound: still no send hint pill (no exception without sound).
    rerender(renderOverlay('locked', false, true, 270, 'no_sound'));
    expect(screen.getByText(en.voice.noSoundNow)).toBeTruthy();
    expect(document.querySelector('[data-voice-hint]')).toBeNull();

    // Once live arrives while locked, the send hint returns; at 4:30 with sound, the near-cap warning shows as always.
    rerender(renderOverlay('locked', false, false, 7));
    expect(screen.getByText(en.voice.hintLocked)).toBeTruthy();
    rerender(renderOverlay('locked', false, false, 270));
    expect(screen.getByText(en.voice.hintLockedNearCap)).toBeTruthy();

    // Held at 5 s without sound (drawing 4e): keeps the held home hint as drawn.
    rerender(renderOverlay('listening', false, true, 5, 'no_sound'));
    expect(screen.getByText(en.voice.hintHome)).toBeTruthy();

    // Once live arrives while holding, the normal home hint stays.
    rerender(renderOverlay('listening', false, false, 7));
    expect(screen.getByText(en.voice.hintHome)).toBeTruthy();
  });
});

describe('VoiceCard recording without Web Audio', () => {
  const recording = (captureState: 'live' | 'recorder' | 'no_sound', liveUnavailable: boolean) => render(
    <I18nextProvider i18n={i18n}>
      <VoiceCard to={{ name: 'Vibey' }} phase="listening" text="" seconds={3} liveUnavailable={liveUnavailable} captureState={captureState} />
    </I18nextProvider>,
  );
  const meterBars = () => Array.from(document.querySelectorAll('[data-voice-meter="live"] span')).map((bar) => (bar as HTMLElement).style.transform);
  /** The live meter animates its bars; a still one does not. */
  const animated = () => document.querySelectorAll('[data-voice-meter="live"] span.will-change-transform').length;

  it('says the take is transcribed on release, and draws no meter it has no level for', () => {
    recording('recorder', true);
    expect(screen.getByRole('status').textContent).toBe(en.voice.liveUnavailable);
    expect(document.querySelector('[data-voice-meter]')).toBeNull();
    // A dot that breathes only where motion is allowed.
    const mark = document.querySelector('[data-voice-recording]');
    expect(mark?.querySelector('.motion-safe\\:animate-pulse')).toBeTruthy();
  });

  it('says when the microphone gives no sound, its meter flat, and the take goes on', () => {
    recording('no_sound', true);
    expect(screen.getByRole('status').textContent).toBe(en.voice.noSoundNow);
    expect(screen.queryByText(en.voice.liveUnavailable)).toBeNull();
    expect(animated()).toBe(0);
    expect(new Set(meterBars()).size).toBe(1);
  });

  it('draws the live level otherwise', () => {
    recording('live', false);
    expect(screen.queryByText(en.voice.liveUnavailable)).toBeNull();
    expect(screen.queryByText(en.voice.noSoundNow)).toBeNull();
    expect(animated()).toBeGreaterThan(0);
  });
});

describe('VoiceCard weak-connection notice', () => {
  it('shows exact zh and en weak-connection copy right in the preview area when empty, without duplicating liveUnavailable', async () => {
    const renderCard = (extra?: { text?: string; liveUnavailable?: boolean; phase?: 'listening' | 'armed' | 'settling'; captureState?: 'live' | 'no_sound' }) => (
      <I18nextProvider i18n={i18n}>
        <VoiceCard
          to={{ name: 'Vibey' }}
          phase={extra?.phase ?? 'listening'}
          text={extra?.text ?? ''}
          seconds={4}
          weakConnection
          liveUnavailable={extra?.liveUnavailable ?? true}
          captureState={extra?.captureState ?? 'live'}
        />
      </I18nextProvider>
    );

    const { rerender } = render(renderCard());
    expect(screen.getByText('Weak connection: your words will be recognized when you finish')).toBeTruthy();
    expect(screen.queryByText(en.pet.voice.listening)).toBeNull();
    expect(screen.queryByText(en.voice.liveUnavailable)).toBeNull();

    await i18n.changeLanguage('zh');
    try {
      rerender(renderCard());
      expect(screen.getByText('网络不稳，说完再一起识别')).toBeTruthy();
      expect(screen.queryByText(zh.voice.liveUnavailable)).toBeNull();
    } finally {
      await i18n.changeLanguage('en');
    }

    // Mid-stream stall: keeps already-recognized words visible AND shows the weak-connection status once.
    rerender(renderCard({ text: '前面已经说的话' }));
    expect(screen.getByText('前面已经说的话')).toBeTruthy();
    expect(screen.getByRole('status').textContent).toBe('Weak connection: your words will be recognized when you finish');
    expect(screen.queryByText(en.voice.liveUnavailable)).toBeNull();

    // Hidden while armed to cancel, when no_sound takes priority, or while settling.
    rerender(renderCard({ phase: 'armed' }));
    expect(screen.queryByText('Weak connection: your words will be recognized when you finish')).toBeNull();
    rerender(renderCard({ captureState: 'no_sound' }));
    expect(screen.getByText(en.voice.noSoundNow)).toBeTruthy();
    expect(screen.queryByText('Weak connection: your words will be recognized when you finish')).toBeNull();
    rerender(renderCard({ phase: 'settling' }));
    expect(screen.queryByText('Weak connection: your words will be recognized when you finish')).toBeNull();
  });
});

describe('VoiceCard header with a 60-character title at 390 px', () => {
  const LONG_TITLE = 'Issue #4696: config.json schema migration and fallback tests';

  it.each([
    { lng: 'zh', phase: 'locked' as const, seconds: 6, avatar: undefined, statusText: '锁定中' },
    { lng: 'zh', phase: 'locked' as const, seconds: 280, avatar: undefined, statusText: '锁定中' },
    { lng: 'zh', phase: 'recording' as const, seconds: 6, avatar: undefined, statusText: '0:06' },
    { lng: 'zh', phase: 'locked' as const, seconds: 6, avatar: { kind: 'mascot' as const }, statusText: '锁定中' },
    { lng: 'zh', phase: 'interrupted' as const, seconds: 6, avatar: undefined, statusText: zh.voice.cutOff },
    { lng: 'en', phase: 'locked' as const, seconds: 6, avatar: undefined, statusText: 'Locked' },
    { lng: 'en', phase: 'locked' as const, seconds: 280, avatar: { kind: 'mascot' as const }, statusText: 'Locked' },
    { lng: 'en', phase: 'recording' as const, seconds: 6, avatar: undefined, statusText: '0:06' },
  ])(
    'keeps $lng $phase ($seconds s) chip non-wrapping and lets the 60-char title truncate',
    async ({ lng, phase, seconds, avatar, statusText }) => {
      await i18n.changeLanguage(lng);
      try {
        const titleText = lng === 'zh' ? `发到「${LONG_TITLE}」` : `To “${LONG_TITLE}”`;
        const { container } = render(
          <I18nextProvider i18n={i18n}>
            <div style={{ width: 390 }}>
              <VoiceCard
                to={avatar ? { name: LONG_TITLE, avatar, title: titleText } : { name: LONG_TITLE, title: titleText }}
                phase={phase}
                text="Hello"
                seconds={seconds}
              />
            </div>
          </I18nextProvider>,
        );
        const header = container.querySelector('.flex.items-center.gap-2.text-xs') as HTMLElement;
        const icon = header.firstElementChild as HTMLElement;
        const title = screen.getByText(titleText);
        const status = header.lastElementChild as HTMLElement;

        expect(icon.className).toContain('shrink-0');
        expect(title.className).toContain('min-w-0');
        expect(title.className).toContain('flex-1');
        expect(title.className).toContain('truncate');
        expect(status.textContent).toContain(statusText);
        expect(status.className).toContain('shrink-0');
        expect(status.className).toContain('whitespace-nowrap');
        if (phase === 'locked') {
          expect(status.querySelector('.voice-rec-dot')?.className).toContain('shrink-0');
        }
      } finally {
        await i18n.changeLanguage('en');
      }
    },
  );
});

describe('VoiceCard in-place streaming cleanup while settling', () => {
  it('renders tidied ink, seam marker, muted raw tail, lower fade while streaming, and scrolls back to line 1 then follows seam', () => {
    const scrollTo = vi.fn();
    const { container, rerender } = render(
      <I18nextProvider i18n={i18n}>
        <VoiceCard
          to={{ name: 'Vibey' }}
          phase="settling"
          streamTidy
          text=""
          stash={'这是一段很长的语音原话，用来测试松手后先淡色留在原地并回到第一行。'.repeat(4)}
          seconds={55}
        />
      </I18nextProvider>,
    );

    const scroller = container.querySelector('[aria-live="polite"]') as HTMLDivElement;
    const tidied = container.querySelector('[data-voice-tidied]') as HTMLSpanElement;
    const seam = container.querySelector('[data-voice-seam]') as HTMLSpanElement;
    const raw = container.querySelector('[data-voice-raw]') as HTMLSpanElement;
    const fadeBelow = container.querySelector('[data-voice-fade-below]') as HTMLDivElement;

    expect(tidied.className).toContain('text-foreground');
    expect(tidied.textContent).toBe('');
    expect(raw.className).toContain('text-muted');
    expect(raw.textContent).toContain('这是一段很长的语音原话');
    expect(seam).toBeTruthy();
    expect(scroller.querySelector('p')?.className).toContain('whitespace-pre-wrap');

    // Simulate a tall scrollable card (scrollHeight 400, clientHeight 160) and seam moving from line 1 to line 6.
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 400 });
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 160 });
    scroller.scrollTo = scrollTo;
    Object.defineProperty(seam, 'offsetTop', { configurable: true, value: 0 });

    rerender(
      <I18nextProvider i18n={i18n}>
        <VoiceCard
          to={{ name: 'Vibey' }}
          phase="settling"
          streamTidy
          text="第一句整理好了，"
          stash={'剩余的原话继续留在后面。'.repeat(8)}
          seconds={55}
        />
      </I18nextProvider>,
    );
    expect(scrollTo).toHaveBeenCalledWith({ top: 0, behavior: 'smooth' });
    expect(fadeBelow.hidden).toBe(false);

    // Seam advances to offsetTop=174 (~line 6 at 29px line-height) -> scrolls to ~116 (keeping seam on line 3).
    Object.defineProperty(seam, 'offsetTop', { configurable: true, value: 174 });
    rerender(
      <I18nextProvider i18n={i18n}>
        <VoiceCard
          to={{ name: 'Vibey' }}
          phase="settling"
          streamTidy
          text={'第一句整理好了。\n\n1. 列表第一条。\n2. 列表第二条。'}
          stash="最后剩下的原话。"
          seconds={55}
        />
      </I18nextProvider>,
    );
    expect(scrollTo).toHaveBeenLastCalledWith({ top: 116, behavior: 'smooth' });
    expect(fadeBelow.hidden).toBe(false);

    // Final stretch turns all ink (stash="") while streamTidy stays true -> scrolls cleanly to the end and hides fadeBelow.
    Object.defineProperty(seam, 'offsetTop', { configurable: true, value: 380 });
    rerender(
      <I18nextProvider i18n={i18n}>
        <VoiceCard
          to={{ name: 'Vibey' }}
          phase="settling"
          streamTidy
          text={'第一句整理好了。\n\n1. 列表第一条。\n2. 列表第二条。\n3. 全部整理完成。'}
          stash=""
          seconds={55}
        />
      </I18nextProvider>,
    );
    expect(scrollTo).toHaveBeenLastCalledWith({ top: 240, behavior: 'smooth' });
    expect(fadeBelow.hidden).toBe(true);

    // Non-streaming settling (e.g. Edit release with a long muted recognizer tail, or short take):
    // streamTidy=false never runs seam scroll-follow and keeps fadeBelow hidden.
    scrollTo.mockClear();
    Object.defineProperty(seam, 'offsetTop', { configurable: true, value: 40 });
    rerender(
      <I18nextProvider i18n={i18n}>
        <VoiceCard
          to={{ name: 'Vibey' }}
          phase="settling"
          streamTidy={false}
          text="前面已认出"
          stash={'仍在改动的长尾词'.repeat(15)}
          seconds={15}
        />
      </I18nextProvider>,
    );
    expect(scrollTo).not.toHaveBeenCalled();
    expect(fadeBelow.hidden).toBe(true);
  });
});
