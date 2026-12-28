import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type PointerEvent, type TouchEvent } from 'react';
import clsx from 'clsx';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { ApiError, useApi } from '../../context/ApiContext';
import type { MessageVersion, MessageVersions } from '../../lib/apiClient/types/sessions';
import { formatLocalDateTime, formatLocalDayOrSeconds } from '../../lib/relativeTime';
import { resultFooterParts } from '../../lib/resultFooter';
import { drawVersion, firstChange } from '../../lib/versionMarks';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import { Markdown } from '../ui/markdown';
import { Skeleton, SkeletonShimmer } from '../ui/skeleton';

/** How far a finger goes sideways before it means the version beside this one. */
const SWIPE = 56;
/** Before this the finger has not said which way it goes (as the sheet's own drag: lib/sheetDrag). */
const SLOP = 6;

/** Whether something between `target` and `within` scrolls sideways itself: a wide table, a code block. */
function scrollsSideways(target: EventTarget, within: Element): boolean {
  for (let node = target instanceof Element ? target : null; node && node !== within; node = node.parentElement) {
    if (node.scrollWidth > node.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(node).overflowX)) return true;
  }
  return false;
}

const bodyOf = (version: MessageVersion) =>
  resultFooterParts({ author: 'agent', type: 'result', text: version.text, content: version.content }).body;

function Rendered({ version }: { version: MessageVersion }) {
  return (
    <Markdown content={bodyOf(version)} references={version.content.references} agentMentions interactive={false} className="vr-markdown--inherit-size" />
  );
}

/** The buttons a version was sent with: what was offered, not an offer. */
function OfferedButtons({ now, was }: { now: string[]; was: string[] | null }) {
  const gone = (was ?? []).filter((each) => !now.includes(each));
  if (now.length + gone.length === 0) return null;
  const pill = 'rounded-full border border-border-strong px-3 py-1 text-xs';
  return (
    <div data-version-buttons="" className="mt-3 flex flex-wrap gap-1.5">
      {now.map((each) => {
        const fresh = was !== null && !was.includes(each);
        return <span key={each} data-changed-piece={fresh ? 'in' : undefined} className={clsx(pill, 'text-foreground', fresh && 'bg-mint/25')}>{each}</span>;
      })}
      {gone.map((each) => (
        <span key={each} data-changed-piece="out" className={clsx(pill, 'text-muted line-through')}>{each}</span>
      ))}
    </div>
  );
}

/**
 * The earlier versions of a message its partner rewrote, one at a time, each with what it changed marked in
 * the message itself (ui/design: chat/versions). It opens on the newest one, where the change is. A version
 * that arrives while it is open moves nothing: the count grows and the way forward turns mint.
 */
export function MessageVersionsSheet({ open, onOpenChange, sessionId, messageId, revision, fontSize }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sessionId: string;
  messageId: string;
  /** The revision the transcript shows: when it rises there is one more version to read. */
  revision: number | undefined;
  fontSize?: string;
}) {
  const { t } = useTranslation();
  const api = useApi();
  const [read, setRead] = useState<MessageVersions | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  // `here` is the version in the sheet, `known` the newest one he has stood on: held as versions, because a
  // place in the list moves as more are written.
  const [here, setHere] = useState<MessageVersion | null>(null);
  const [known, setKnown] = useState<MessageVersion | null>(null);

  // Several rewrites in a row start several reads: the newest answer counts, whichever comes last.
  const reads = useRef({ started: 0, applied: 0 });
  useEffect(() => {
    if (!open) return;
    const mine = (reads.current.started += 1);
    api.getMessageVersions(sessionId, messageId).then(
      (answer) => {
        if (mine < reads.current.applied) return;
        if (!answer || !Array.isArray(answer.versions) || answer.versions.length === 0) {
          if (mine === reads.current.started) setFailed(true);
          return;
        }
        reads.current.applied = mine;
        const newest = answer.versions[answer.versions.length - 1];
        setFailed(false);
        setRead(answer);
        setHere((held) => held ?? newest);
        setKnown((held) => held ?? newest);
      },
      (err) => {
        if (mine !== reads.current.started) return;
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          reads.current.applied = mine;
          setRead(null);
          setHere(null);
          setKnown(null);
        }
        setFailed(true);
      },
    );
  }, [api, attempt, messageId, open, revision, sessionId]);

  const versions = read?.versions ?? [];
  const count = versions.length;
  // The newest wording can get a new number without being rewritten (a reply that could not be sent puts it
  // back): then the moment it was written tells it.
  const placeOf = (version: MessageVersion | null) => {
    const byNumber = versions.findIndex((each) => each.revision === version?.revision);
    return byNumber >= 0 ? byNumber : versions.map((each) => each.at).lastIndexOf(version?.at ?? '');
  };
  const at = Math.max(0, placeOf(here));
  const seen = placeOf(known);
  const shown = count > 0 ? versions[at] : null;
  const before = at > 0 ? versions[at - 1] : null;
  const earlier = read ? read.total - count : 0;
  const go = (to: number) => {
    const next = versions[Math.max(0, Math.min(count - 1, to))];
    if (!next) return;
    setHere(next);
    if (next === versions[count - 1]) setKnown(next);
  };

  const nowRef = useRef<HTMLDivElement>(null);
  const wasRef = useRef<HTMLDivElement>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);
  // State, not a ref: the dialog takes its inside off the page and puts it back with the chat's own surface.
  const [page, setPage] = useState<HTMLDivElement | null>(null);
  const [anew, setAnew] = useState(false);
  // The sheet never gets shorter while he goes through the versions: nothing jumps under the finger.
  const [floor, setFloor] = useState(0);
  // What the drawing is made of: a read that brings the same words again draws nothing and scrolls nothing.
  const isFirst = before === null;
  const drawn = JSON.stringify([shown?.text, shown?.content, shown?.at, before?.text, before?.content]);
  useLayoutEffect(() => {
    const scroller = scrollerRef.current;
    if (!page || !scroller || !nowRef.current) return;
    const { anew: plain } = drawVersion(page, nowRef.current, isFirst ? null : wasRef.current);
    setAnew(plain);
    const height = scroller.closest<HTMLElement>('[role="dialog"]')?.offsetHeight ?? 0;
    setFloor((had) => Math.max(had, height));
    const first = plain ? null : firstChange(scroller);
    if (!first) {
      scroller.scrollTop = 0;
      return;
    }
    const top = first.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
    if (top < scroller.scrollTop || top > scroller.scrollTop + scroller.clientHeight - 48) {
      scroller.scrollTop = Math.max(0, top - scroller.clientHeight / 3);
    }
  }, [page, drawn]);

  // A swipe goes through time: towards the right, the version before. The sheet's own drag down reads the
  // same first moves the other way round (lib/sheetDrag), so one gesture is never both.
  const swipe = useRef<{ x: number; y: number; sideways: boolean } | null>(null);
  const onTouchStart = (event: TouchEvent<HTMLDivElement>) => {
    const touch = event.touches[0];
    swipe.current = event.touches.length === 1 && !scrollsSideways(event.target, event.currentTarget)
      ? { x: touch.clientX, y: touch.clientY, sideways: false }
      : null;
  };
  const onTouchMove = (event: TouchEvent<HTMLDivElement>) => {
    const from = swipe.current;
    if (!from || from.sideways) return;
    const dx = Math.abs(event.touches[0].clientX - from.x);
    const dy = Math.abs(event.touches[0].clientY - from.y);
    if (Math.max(dx, dy) < SLOP) return;
    if (dx > dy) from.sideways = true;
    else swipe.current = null;
  };
  const onTouchEnd = (event: TouchEvent<HTMLDivElement>) => {
    const from = swipe.current;
    swipe.current = null;
    if (!from?.sideways) return;
    const dx = event.changedTouches[0].clientX - from.x;
    const dy = event.changedTouches[0].clientY - from.y;
    if (Math.abs(dx) > SWIPE && Math.abs(dx) > Math.abs(dy) * 2) go(at + (dx > 0 ? -1 : 1));
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    event.stopPropagation();
    go(at + (event.key === 'ArrowLeft' ? -1 : 1));
  };
  const scrub = (event: PointerEvent<HTMLDivElement>) => {
    const track = event.currentTarget.getBoundingClientRect();
    go(Math.floor(((event.clientX - track.left) / track.width) * count));
  };

  const place = t('chat.versions.place', { at: earlier + at + 1, total: read?.total ?? 0 });
  // At either end the arrow only says so: a disabled button would lose the focus, and with it the arrow keys.
  const arrow = 'relative grid size-11 shrink-0 place-items-center rounded-full text-foreground aria-disabled:text-muted aria-disabled:opacity-40';
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        closeLabel={t('common.close')}
        aria-describedby={undefined}
        data-message-versions=""
        // Never taller than a turned phone or a smaller window has room for.
        className="flex min-h-[min(var(--versions-floor),100dvh-2rem)] flex-col gap-3 overflow-hidden outline-none max-md:min-h-[min(var(--versions-floor),90dvh)] md:max-w-xl"
        style={{ '--versions-floor': `${floor}px` } as CSSProperties}
        onKeyDown={onKeyDown}
        // The sheet itself, so that the arrow keys work and no control is lit before he touched one.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          (event.currentTarget as HTMLElement).focus();
        }}
      >
        <DialogHeader>
          <DialogTitle asChild>
            <div className="flex min-h-5 flex-wrap items-baseline gap-x-2 gap-y-1 pr-8 text-sm" aria-live="polite" aria-atomic="true">
              {shown ? (
                <>
                  <span className="font-semibold tabular-nums text-foreground">{place}</span>
                  <time dateTime={shown.at} title={formatLocalDateTime(shown.at)} className="text-xs font-normal tabular-nums text-muted">
                    {formatLocalDayOrSeconds(shown.at)}
                  </time>
                  {anew && <span className="text-xs font-normal text-muted">{t('chat.versions.anew')}</span>}
                </>
              ) : (
                <span className="font-semibold text-foreground">{t('chat.rewrittenMark')}</span>
              )}
            </div>
          </DialogTitle>
        </DialogHeader>
        {shown ? (
          <>
            <div
              ref={scrollerRef}
              data-version-body=""
              className="min-h-0 flex-1 touch-pan-y overflow-y-auto overscroll-contain"
              style={{ fontSize }}
              onTouchStart={onTouchStart}
              onTouchMove={onTouchMove}
              onTouchEnd={onTouchEnd}
              onTouchCancel={() => {
                swipe.current = null;
              }}
            >
              {/* The renderer's own output, out of sight: what he sees below is a copy of it, with the marks. */}
              <div hidden>
                <div ref={nowRef}><Rendered version={shown} /></div>
                <div ref={wasRef}>{before && <Rendered version={before} />}</div>
              </div>
              <div ref={setPage} data-version-page="" className="leading-relaxed [&_pre]:max-w-full [&_pre]:overflow-x-auto [&_table]:w-full" />
              <OfferedButtons now={shown.content.quick_replies ?? []} was={before ? (before.content.quick_replies ?? []) : null} />
            </div>
            <div className="-mx-2 -mb-2 flex items-center gap-1" data-sheet-no-drag="">
              <button type="button" className={arrow} aria-label={t('chat.versions.older')} aria-disabled={at === 0} onClick={() => go(at - 1)}>
                <ChevronLeft className="size-5" aria-hidden="true" />
              </button>
              <div
                role="slider"
                tabIndex={0}
                aria-label={t('chat.rewrittenMark')}
                aria-valuetext={place}
                aria-valuemin={earlier + 1}
                aria-valuemax={read?.total}
                aria-valuenow={earlier + at + 1}
                className="flex h-11 min-w-0 flex-1 touch-none items-center gap-0.5 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-ring"
                onPointerDown={(event) => {
                  event.currentTarget.setPointerCapture(event.pointerId);
                  scrub(event);
                }}
                onPointerMove={(event) => {
                  if (event.currentTarget.hasPointerCapture(event.pointerId)) scrub(event);
                }}
              >
                {versions.map((each, index) => (
                  <span
                    key={each.revision}
                    data-version-segment={index === at ? 'here' : index > seen ? 'new' : ''}
                    className={clsx('h-1 min-w-0 flex-1 rounded-full', index === at ? 'bg-foreground' : index > seen ? 'bg-mint' : 'bg-border-strong')}
                  />
                ))}
              </div>
              <button type="button" className={arrow} aria-label={t('chat.versions.newer')} aria-disabled={at >= count - 1} onClick={() => go(at + 1)}>
                <ChevronRight className="size-5" aria-hidden="true" />
                {seen < count - 1 && <span data-version-news="" className="absolute right-2 top-2 size-1.5 rounded-full bg-mint" aria-hidden="true" />}
              </button>
            </div>
          </>
        ) : failed ? (
          <button
            type="button"
            className="min-h-11 self-start text-sm text-muted underline underline-offset-2 hover:text-foreground"
            onClick={() => {
              setFailed(false);
              setAttempt((had) => had + 1);
            }}
          >
            {t('projects.loadFailed')}
          </button>
        ) : (
          <SkeletonShimmer label={t('common.loading')} className="flex flex-col gap-2 pb-11">
            <Skeleton className="h-3 w-full" />
            <Skeleton className="h-3 w-3/5" />
          </SkeletonShimmer>
        )}
      </DialogContent>
    </Dialog>
  );
}
