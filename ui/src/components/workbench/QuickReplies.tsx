import * as React from 'react';
import { Check } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '../ui/button';
import { canAnimate, prefersReducedMotion, type MotionTiming } from '../../lib/motion';
import { pressBeganElsewhere } from '../../lib/pointerPressGuard';
import { readRewriteButtonTiming } from '../../lib/transcriptMotion';
import { useReviseLatestEnabled } from '../../lib/useReviseLatestEnabled';

function isPageVisible(surfaceVisible: boolean): boolean {
  return surfaceVisible && (typeof document === 'undefined' || document.visibilityState !== 'hidden');
}

// Quick-reply buttons under an agent message — the workbench counterpart of the
// IM channels' quick replies (parsed from the same trailing ``---\n[label]…``
// block; see core/reply_enhancer). Clicking one sends its label as a user
// message and LOCKS the group: the chosen button highlights (mint + ✓), the rest
// grey out and stop responding. ``chosen`` is the answer recorded on THIS agent
// message (``content.quick_reply_chosen``) — the single source of truth, so the
// locked state survives reload and is immune to how the user reply is queued or
// merged; a local click also locks instantly. There is no "only the latest
// message is clickable" gate — an older unanswered group stays clickable
// (deferred by product; see docs/plans/workbench-quick-replies.md).
export const QuickReplies: React.FC<{
  options: string[];
  chosen?: string | null;
  // Read-only transcript (an archived session): the group renders exactly as
  // recorded — options, and the ✓ on the chosen one — but is locked outright.
  // The lock already existed for "answered"; a session that can never accept
  // another message is the same non-interactive state, so it reuses it instead
  // of hiding the group and losing part of the transcript.
  readOnly?: boolean;
  /** External override for tests or callers needing an explicit hold. */
  held?: boolean;
  /** Message identity for the press-target guard and revision-raise safety hold. */
  messageId?: string;
  revision?: number | null;
  /** True while the owning surface (Chat or Pet) is visible to the reader. */
  surfaceVisible?: boolean;
  /** True when this group mounts freshly because a rewrite added buttons where
   *  the previous revision had none (0 -> N buttons). */
  initialHold?: boolean;
  /** Optional ref (Chat transcript `followingTailRef`): buttons fade in (`fast, enter`)
   *  after the hold only while following the tail (and never under reduced motion).
   *  When omitted (e.g. Pet), fades in unless reduced motion is active. */
  animateRevealRef?: React.RefObject<boolean>;
  onChoose: (choice: string) => boolean | void | Promise<boolean | void>;
}> = ({
  options,
  chosen,
  readOnly = false,
  held = false,
  messageId,
  revision,
  surfaceVisible = true,
  initialHold = false,
  animateRevealRef,
  onChoose,
}) => {
  const reviseLatestEnabled = useReviseLatestEnabled();
  const [clicked, setClicked] = React.useState<string | null>(null);
  const selected = clicked ?? chosen ?? null;
  const containerRef = React.useRef<HTMLDivElement | null>(null);
  const pendingRevealFadeRef = React.useRef<MotionTiming | null>(null);

  // Self-managed ~530 ms safety hold whenever the same message's revision rises
  // while mounted and visible (or on mount when buttons first appear on a rewrite).
  // Owned solely by its timer, unmount/offload, or hidden page — never cut short
  // by an unrelated animation cancelling (e.g. dots leaving or a new message).
  const [revState, setRevState] = React.useState<{
    messageId: string | undefined;
    revision: number | null | undefined;
    holdGen: number;
  }>(() => ({
    messageId,
    revision,
    holdGen:
      reviseLatestEnabled && initialHold && !readOnly && chosen == null && isPageVisible(surfaceVisible)
        ? 1
        : 0,
  }));

  let activeHoldGen = revState.holdGen;
  if (revState.messageId !== messageId) {
    const nextHoldGen =
      reviseLatestEnabled && initialHold && !readOnly && selected === null && isPageVisible(surfaceVisible)
        ? 1
        : 0;
    setRevState({ messageId, revision, holdGen: nextHoldGen });
    activeHoldGen = nextHoldGen;
  } else if (revState.revision !== revision) {
    const raised =
      reviseLatestEnabled &&
      !readOnly &&
      selected === null &&
      typeof revision === 'number' &&
      revision > 1 &&
      (revState.revision == null || revision > revState.revision) &&
      isPageVisible(surfaceVisible);
    const nextHoldGen = raised ? revState.holdGen + 1 : revState.holdGen;
    setRevState({ messageId, revision, holdGen: nextHoldGen });
    activeHoldGen = nextHoldGen;
  } else if (activeHoldGen > 0 && (!surfaceVisible || !reviseLatestEnabled)) {
    setRevState({ messageId, revision, holdGen: 0 });
    activeHoldGen = 0;
  }

  const selfHeld =
    reviseLatestEnabled && activeHoldGen > 0 && surfaceVisible && !readOnly && selected === null;
  const isHeld = held || selfHeld;
  const locked = readOnly || isHeld || selected !== null;

  React.useEffect(() => {
    if (!selfHeld) return undefined;
    const { holdMs, fadeInFast } = readRewriteButtonTiming();
    const shouldFadeIn =
      !prefersReducedMotion() && (animateRevealRef ? animateRevealRef.current === true : true);
    const release = (animateIn: boolean) => {
      pendingRevealFadeRef.current = animateIn ? fadeInFast : null;
      setRevState((prev) => (prev.holdGen === activeHoldGen ? { ...prev, holdGen: 0 } : prev));
    };
    const timer = window.setTimeout(() => release(shouldFadeIn), holdMs);
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        clearTimeout(timer);
        release(false);
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [selfHeld, activeHoldGen, animateRevealRef]);

  React.useLayoutEffect(() => {
    if (isHeld) return;
    const timing = pendingRevealFadeRef.current;
    if (!timing) return;
    pendingRevealFadeRef.current = null;
    const el = containerRef.current;
    if (el && canAnimate(el)) {
      el.animate([{ opacity: 0 }, { opacity: 1 }], { ...timing, fill: 'backwards' });
    }
  }, [isHeld]);

  // Once the authoritative answer arrives (``chosen`` loaded from the agent
  // message), drop the optimistic lock and let ``chosen`` own the displayed state
  // so the two never diverge.
  React.useEffect(() => {
    if (typeof chosen === 'string') setClicked(null);
  }, [chosen]);

  return (
    <div
      ref={containerRef}
      data-quick-replies=""
      data-quick-replies-held={isHeld ? '' : undefined}
      aria-hidden={isHeld || undefined}
      inert={isHeld || undefined}
      className={clsx('mt-2 flex flex-wrap gap-2', isHeld && 'pointer-events-none opacity-0')}
    >
      {options.map((opt, i) => {
        const isChosen = locked && opt === selected;
        const guardTarget = `quick-reply:${JSON.stringify([messageId ?? '', revision ?? null, i, opt])}`;
        return (
          <Button
            key={`${i}-${opt}`}
            type="button"
            variant="secondary"
            size="sm"
            disabled={locked}
            aria-pressed={isChosen}
            data-press-guard={guardTarget}
            onClick={(event) => {
              if (locked || pressBeganElsewhere(event, guardTarget)) return;
              const result = onChoose(opt);
              if (result === false) return;
              setClicked(opt); // optimistic lock
              // …but if the send never started (network/403), unlock so the user
              // can retry — there's no other retry path until reload.
              void Promise.resolve(result).then((ok) => {
                if (ok === false) setClicked(null);
              });
            }}
            // Chosen stays full-strength (override the base disabled fade) and
            // goes mint; the others ride the base ``disabled:opacity-50`` to grey.
            className={clsx(
              'h-auto gap-1.5 whitespace-normal rounded-lg px-3 py-1.5 text-[13px] font-normal',
              isChosen && 'border-mint/55 bg-mint/15 text-mint-ink hover:bg-mint/15 disabled:opacity-100',
            )}
          >
            {isChosen && <Check className="size-3.5" />}
            {opt}
          </Button>
        );
      })}
    </div>
  );
};
