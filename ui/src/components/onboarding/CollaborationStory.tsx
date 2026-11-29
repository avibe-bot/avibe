import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import { Check, CodeXml, ListChecks, ScanEye, Sparkles, Split, type LucideIcon } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { getBackendUiMeta } from '@/lib/agentBackends';
import { Badge } from '../ui/badge';
import { Card } from '../ui/card';
import { BackendIcon } from '../visual';
import {
  FOLDED_ASSISTANTS,
  PRIMARY_ASSISTANTS,
  RETURN_WIRE,
  STORY_LINEUP,
  WORK_LINES,
  collaborationFrame,
} from './collaborationTimeline';
import { useOnboardingMotion } from './motion';

type StoryWork = 'handoffs' | 'code' | 'review' | 'verify';

const STORY: Partial<Record<string, { icon: LucideIcon; work: StoryWork }>> = {
  vibey: { icon: Split, work: 'handoffs' },
  claude: { icon: CodeXml, work: 'code' },
  codex: { icon: ScanEye, work: 'review' },
  antigravity: { icon: Sparkles, work: 'verify' },
  opencode: { icon: ListChecks, work: 'verify' },
};

const HANDOFF_BARS = [76, 62, 70];
const MINI_CODE_BARS: [number, number][] = [
  [36, 48],
  [28, 60],
  [44, 38],
];
const MINI_REVIEW_DIFF: Partial<Record<number, 'removed' | 'added'>> = { 1: 'removed', 2: 'added' };
const MINI_CHECK_BARS = [78, 62, 70];

function WorkStatus({ active, done, progress }: { active: boolean; done: boolean; progress: number }) {
  return (
    <span className="onboarding-status-glyph" aria-hidden="true">
      {active || done ? (
        <svg className="onboarding-status-mark" viewBox="0 0 20 20" fill="none">
          <circle
            className="onboarding-status-ring"
            cx="10"
            cy="10"
            r="8"
            pathLength="1"
            transform="rotate(-90 10 10)"
            style={{ strokeDashoffset: done ? 0 : 1 - progress }}
          />
          {done && (
            <g className="onboarding-status-check">
              <path d="M8.5 12.5 5.5 9.5" />
              <path d="M8.5 12.5 14.5 6.5" />
            </g>
          )}
        </svg>
      ) : (
        <span className="onboarding-status-dot" />
      )}
    </span>
  );
}

function HubHandoffPlan({ written }: { written: number }) {
  return (
    <div className="onboarding-skeleton onboarding-hub-plan" aria-hidden="true">
      {PRIMARY_ASSISTANTS.map((backend, index) => (
        <div
          key={backend}
          className={`onboarding-handoff-row onboarding-write-line ${
            written > Math.floor((index * WORK_LINES) / PRIMARY_ASSISTANTS.length) ? 'onboarding-write-visible' : ''
          }`}
        >
          <span className="onboarding-handoff-mark">
            <BackendIcon backend={backend} size={16} variant="brand" aria-hidden="true" />
          </span>
          <span className="onboarding-bar onboarding-hub-bar" style={{ width: `${HANDOFF_BARS[index % HANDOFF_BARS.length]}%` }} />
        </div>
      ))}
    </div>
  );
}

function SpokePreview({ work, active, done, written }: { work: StoryWork; active: boolean; done: boolean; written: number }) {
  if (work === 'code' || work === 'review') {
    const diff = work === 'review' ? MINI_REVIEW_DIFF : undefined;
    const revealedLines = work === 'review' ? (active || done ? 3 : 0) : Math.ceil((written / WORK_LINES) * 3);
    return (
      <div
        className={`onboarding-skeleton onboarding-spoke-preview ${work === 'review' ? 'onboarding-skeleton-review' : ''}`}
        aria-hidden="true"
      >
        {MINI_CODE_BARS.map(([first, second], line) => (
          <div
            key={line}
            data-diff={diff?.[line]}
            className={`onboarding-mini-code-row onboarding-write-line ${revealedLines > line ? 'onboarding-write-visible' : ''}`}
          >
            <span className={`onboarding-mini-bar ${line % 2 ? 'onboarding-bar-violet' : 'onboarding-bar-cyan'}`} style={{ width: `${first}%` }} />
            <span className="onboarding-mini-bar" style={{ width: `${second}%` }} />
          </div>
        ))}
      </div>
    );
  }
  return (
    <div
      className={`onboarding-skeleton onboarding-spoke-preview onboarding-spoke-checks ${done ? 'onboarding-tests-done' : ''}`}
      aria-hidden="true"
    >
      {MINI_CHECK_BARS.map((width, line) => (
        <div key={line} className="onboarding-mini-check-row" style={{ '--test-index': line } as CSSProperties}>
          <span className="onboarding-test-check onboarding-mini-check">
            <Check size={8} strokeWidth={3} />
          </span>
          <span className="onboarding-mini-bar" style={{ width: `${width}%` }} />
        </div>
      ))}
    </div>
  );
}

type Handoff = { wire: number; progress: number } | null;

function Pulse({ d, progress, glowId }: { d: string; progress: number; glowId: string }) {
  const style = {
    strokeDashoffset: 16 - 100 * progress,
    opacity: Math.max(0, Math.min(1, progress / 0.08, (1 - progress) / 0.06)),
  };
  return (
    <g data-testid="handoff-pulse">
      <path className="onboarding-pulse-halo" d={d} pathLength={100} style={{ ...style, filter: `url(#${glowId})` }} />
      <path className="onboarding-pulse-core" d={d} pathLength={100} style={style} />
    </g>
  );
}

function Glow({ id }: { id: string }) {
  return (
    <defs>
      <filter id={id} x="-100%" y="-500%" width="300%" height="1100%">
        <feGaussianBlur stdDeviation="3" />
      </filter>
    </defs>
  );
}

type WireGeometry = { width: number; height: number; hubY: number; spokeYs: number[] };

const FALLBACK_WIRES: WireGeometry = { width: 52, height: 284, hubY: 118, spokeYs: [36, 114, 192] };

const round = (value: number) => Math.round(value * 100) / 100;

function branchPath(width: number, fromY: number, toY: number, reverse = false): string {
  const mid = round(width / 2);
  if (Math.abs(fromY - toY) < 1) {
    return reverse ? `M ${round(width)} ${round(toY)} H 0` : `M 0 ${round(fromY)} H ${round(width)}`;
  }
  const r = Math.min(10, Math.abs(toY - fromY) / 2, mid - 2);
  const dy = toY > fromY ? r : -r;
  if (!reverse) {
    return `M 0 ${round(fromY)} H ${round(mid - r)} Q ${mid} ${round(fromY)} ${mid} ${round(fromY + dy)}`
      + ` V ${round(toY - dy)} Q ${mid} ${round(toY)} ${round(mid + r)} ${round(toY)} H ${round(width)}`;
  }
  return `M ${round(width)} ${round(toY)} H ${round(mid + r)} Q ${mid} ${round(toY)} ${mid} ${round(toY - dy)}`
    + ` V ${round(fromY + dy)} Q ${mid} ${round(fromY)} ${round(mid - r)} ${round(fromY)} H 0`;
}

function HubSpokeWires({ stage, handoff }: { stage: HTMLElement | null; handoff: Handoff }) {
  const glowId = useId();
  const bandRef = useRef<HTMLDivElement | null>(null);
  const [geometry, setGeometry] = useState<WireGeometry>(FALLBACK_WIRES);

  const measure = useCallback(() => {
    const band = bandRef.current;
    if (!band || !stage) return;
    const width = band.offsetWidth;
    const height = band.offsetHeight;
    const hub = stage.querySelector<HTMLElement>('.onboarding-collaboration-hub');
    const spokes = Array.from(stage.querySelectorAll<HTMLElement>('.onboarding-collaboration-spoke'));
    if (!hub || spokes.length === 0 || width === 0 || height === 0) return;
    // Measure layout-space positions relative to `stage` so CSS entrance transforms
    // on the hub/spoke cards never skew the SVG wire endpoints.
    const topInStage = (el: HTMLElement) => {
      let top = 0;
      let node: HTMLElement | null = el;
      while (node && node !== stage) {
        top += node.offsetTop;
        node = node.offsetParent as HTMLElement | null;
      }
      return top;
    };
    const bandTop = topInStage(band);
    const midY = (el: HTMLElement) => round(topInStage(el) + el.offsetHeight / 2 - bandTop);
    const next: WireGeometry = {
      width: round(width),
      height: round(height),
      hubY: midY(hub),
      spokeYs: spokes.map(midY),
    };
    setGeometry((prev) =>
      prev.width === next.width
        && prev.height === next.height
        && prev.hubY === next.hubY
        && prev.spokeYs.length === next.spokeYs.length
        && prev.spokeYs.every((y, i) => y === next.spokeYs[i])
        ? prev
        : next);
  }, [stage]);

  useLayoutEffect(measure, [measure]);

  useEffect(() => {
    if (!stage || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(stage);
    return () => observer.disconnect();
  }, [measure, stage]);

  const forwardPaths = geometry.spokeYs.map((y) => branchPath(geometry.width, geometry.hubY, y, false));
  const lastSpokeY = geometry.spokeYs[geometry.spokeYs.length - 1] ?? geometry.hubY;
  const returnPath = branchPath(geometry.width, geometry.hubY, lastSpokeY, true);

  return (
    <div ref={bandRef} className="onboarding-hub-wires" aria-hidden="true">
      <svg viewBox={`0 0 ${geometry.width} ${geometry.height}`} width="100%" height="100%" fill="none">
        <Glow id={glowId} />
        {forwardPaths.map((d, index) => (
          <g key={`branch-${index}`}>
            <path className="onboarding-wire" d={d} />
            {handoff?.wire === index && <Pulse d={d} progress={handoff.progress} glowId={glowId} />}
          </g>
        ))}
        {handoff?.wire === RETURN_WIRE && <Pulse d={returnPath} progress={handoff.progress} glowId={glowId} />}
        <circle cx={0} cy={geometry.hubY} r={3} className="onboarding-port" />
        {geometry.spokeYs.map((y, index) => (
          <circle key={`port-${index}`} cx={geometry.width} cy={y} r={3} className="onboarding-port" />
        ))}
      </svg>
    </div>
  );
}

/** The design has no playback controls, so the loop starts with the screen and owns itself. */
export function CollaborationStory({ active = true }: { active?: boolean }) {
  const { t } = useTranslation();
  const { ref: attachMotion, reducedMotion, running } = useOnboardingMotion(active);
  const [stage, setStage] = useState<HTMLElement | null>(null);
  const attachStage = useCallback((node: HTMLDivElement | null) => {
    setStage(node);
    attachMotion(node);
  }, [attachMotion]);
  const [elapsed, setElapsed] = useState(0);
  useEffect(() => {
    if (!running) return;
    let previous = performance.now();
    const timer = window.setInterval(() => {
      const now = performance.now();
      const delta = now - previous;
      previous = now;
      setElapsed((value) => value + delta);
    }, 16);
    return () => window.clearInterval(timer);
  }, [running]);

  const frame = collaborationFrame(elapsed, reducedMotion);
  const hubBackend = STORY_LINEUP[0];
  const hubDone = frame.done[0];
  const hubActive = frame.active === 0;
  const hubState = hubDone ? 'complete' : hubActive ? 'working' : 'waiting';
  const handedOff = { count: PRIMARY_ASSISTANTS.length };
  const hubCaption = frame.summary
    ? t('onboarding.story.summary')
    : t(`onboarding.story.${hubBackend}.${hubDone ? 'complete' : 'working'}`, handedOff);

  return (
    <section className="onboarding-story" aria-label={t('onboarding.story.label')}>
      <p className="sr-only">{t('onboarding.story.description')}</p>
      <div
        ref={attachStage}
        className="onboarding-collaboration onboarding-collaboration--hub"
        data-reduced-motion={reducedMotion}
        data-motion={running ? 'running' : 'paused'}
      >
        {/* Left: Built-in Vibey coordinator anchor */}
        <Card
          className="onboarding-collaboration-card onboarding-collaboration-hub"
          data-active={hubActive}
          data-state={hubState}
          data-backend={hubBackend}
          aria-label={getBackendUiMeta(hubBackend).label}
        >
          <div className="onboarding-card-identity">
            <span className="onboarding-card-logo">
              <BackendIcon backend={hubBackend} size={28} variant="brand" aria-hidden="true" />
            </span>
            <span className="onboarding-card-title">
              <strong className="onboarding-card-name">{getBackendUiMeta(hubBackend).label}</strong>
              <span className="onboarding-card-role">{t(`onboarding.story.${hubBackend}.role`)}</span>
            </span>
            <Badge variant="success" className="ml-auto font-medium tracking-normal">
              <span className="size-1.5 rounded-full bg-mint" />
              {t('settings.backends.builtinBadge')}
            </Badge>
          </div>
          <div className="onboarding-story-status" aria-hidden="true">
            <Split size={13} strokeWidth={1.7} className="onboarding-status-icon" />
            <span key={hubCaption} className="onboarding-status-text onboarding-status-enter">
              {hubCaption}
            </span>
            <WorkStatus active={hubActive} done={hubDone} progress={frame.progress[0]} />
          </div>
          <HubHandoffPlan written={reducedMotion ? WORK_LINES : frame.written[0]} />
          <p className="onboarding-hub-caption" data-returning={frame.returning}>
            {t(frame.returning ? 'onboarding.story.returnCaption' : 'onboarding.story.caption')}
          </p>
        </Card>

        {/* Center: Desktop branching relay wires, mobile subtle vertical drop */}
        <HubSpokeWires stage={stage} handoff={frame.handoff} />
        <div className="onboarding-hub-connector-mobile" aria-hidden="true" />

        {/* Right: Stacked primary backends + quiet overflow strip */}
        <div className="onboarding-collaboration-spokes">
          {PRIMARY_ASSISTANTS.map((backend, spokeIndex) => {
            const index = spokeIndex + 1;
            const done = frame.done[index];
            const isActive = frame.active === index;
            const state = done ? 'complete' : isActive ? 'working' : 'waiting';
            const part = STORY[backend];
            const Icon = part?.icon;
            const caption = t(`onboarding.story.${backend}.${done ? 'complete' : isActive ? 'working' : 'waiting'}`, handedOff);
            return (
              <Card
                key={backend}
                className="onboarding-collaboration-card onboarding-collaboration-spoke"
                style={{ '--stagger-index': spokeIndex + 1 } as CSSProperties}
                data-active={isActive}
                data-state={state}
                data-backend={backend}
                aria-label={getBackendUiMeta(backend).label}
              >
                <div className="onboarding-spoke-main">
                  <span className="onboarding-card-logo">
                    <BackendIcon backend={backend} size={26} variant="brand" aria-hidden="true" />
                  </span>
                  <div className="onboarding-spoke-copy">
                    <div className="onboarding-spoke-headline">
                      <strong className="onboarding-card-name">{getBackendUiMeta(backend).label}</strong>
                      <span className="onboarding-card-role onboarding-spoke-role">{t(`onboarding.story.${backend}.role`)}</span>
                    </div>
                    <div className="onboarding-story-status onboarding-spoke-status" aria-hidden="true">
                      {Icon && <Icon size={12} strokeWidth={1.7} className="onboarding-status-icon" />}
                      <span key={caption} className="onboarding-status-text onboarding-status-enter">
                        {caption}
                      </span>
                    </div>
                  </div>
                </div>
                {part && (
                  <SpokePreview
                    work={part.work}
                    active={isActive}
                    done={done}
                    written={reducedMotion ? WORK_LINES : frame.written[index]}
                  />
                )}
                <WorkStatus active={isActive} done={done} progress={frame.progress[index]} />
              </Card>
            );
          })}

          {FOLDED_ASSISTANTS.length > 0 && (
            <div
              className="onboarding-collaboration-overflow"
              style={{ '--stagger-index': PRIMARY_ASSISTANTS.length + 1 } as CSSProperties}
            >
              {FOLDED_ASSISTANTS.map((backend) => (
                <span key={backend} className="onboarding-overflow-item">
                  <BackendIcon backend={backend} size={16} variant="brand" aria-hidden="true" />
                  <span className="onboarding-overflow-name">{getBackendUiMeta(backend).label}</span>
                </span>
              ))}
              <span className="onboarding-overflow-sep" aria-hidden="true" />
              <span className="onboarding-overflow-hint">{t('onboarding.story.overflowHint')}</span>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
