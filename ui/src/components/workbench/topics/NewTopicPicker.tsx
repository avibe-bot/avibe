import { forwardRef, useCallback, useContext, useImperativeHandle, useMemo, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { FolderPlus } from 'lucide-react';
import clsx from 'clsx';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover';
import type { WorkbenchProject } from '@/context/ApiContext';
import { ApiContext } from '@/context/apiContextInstance';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useUnsavedChangesActionGuard } from '@/context/useUnsavedChangesActionGuard';
import { botsInFixedOrder, type Bot } from '@/lib/bots';
import { seedPendingTopicCarriedDraft, startPendingTopicCreate } from '@/lib/pendingTopicCreate';
import { canCreateLocalProject } from '@/lib/sessionInfo';
import { abandonCarriedKeyboard, carrySoftKeyboard } from '@/lib/softKeyboard';
import { useCommitOwnTopicAction, useHoldTopicList } from '@/lib/topicList/heldOrder';
import { LazyNewProjectDialog } from '../LazyNewProjectDialog';
import { NeutralAgentFace } from './NeutralAgentFace';
import { newTopicPath } from './newTopicPath';
import { useSheetBackClose } from './useSheetBackClose';

const FACE_SIZE = { sheet: 48, popover: 32 } as const;

export interface NewTopicRequest {
  /** The Project whose ＋ was pressed; null for the ＋ on top of the list. */
  project: Pick<WorkbenchProject, 'id' | 'display_name'> | null;
  /** The ＋ itself: where the popover stands and focus returns to. */
  anchor?: HTMLElement | null;
}

export interface NewTopicPickerHandle {
  open: (request: NewTopicRequest) => void;
}

export interface NewTopicPickerProps {
  /** `sheet` rises from the bottom (phone); `popover` stands at the ＋ (desktop sidebar). */
  presentation: 'sheet' | 'popover';
  /** Whether the ＋ on top also offers a new Project. */
  offerNewProject?: boolean;
  onProjectCreated?: (project: WorkbenchProject) => void;
  /** Before the page is left for the new topic. */
  onLeave?: () => void;
  /** The place whose ＋ is open (null for the one on top), or undefined once closed. */
  onOpenChange?: (place: string | null | undefined) => void;
}

/**
 * What a ＋ opens: with whom. The partners' faces, each at a place that never moves, then a
 * temporary Agent; one tap and he is in the topic. Nothing is preselected or remembered, and
 * nothing is left to choose on the page behind it. Where there is nobody to choose from (only who
 * manages the instance opens topics with partners) the ＋ goes straight to the page.
 */
export const NewTopicPicker = forwardRef<NewTopicPickerHandle, NewTopicPickerProps>(function NewTopicPicker(
  { presentation, offerNewProject = false, onProjectCreated, onLeave, onOpenChange },
  ref,
) {
  const { t } = useTranslation();
  const api = useContext(ApiContext);
  const navigate = useNavigate();
  const { capabilities } = useInstanceAuthorization();
  const { bots, loaded, canManage, mainBotUnavailable, displayName } = useBots();
  const authorizeRouteAction = useUnsavedChangesActionGuard();
  const commitOwnAction = useCommitOwnTopicAction();
  // The last request stays while the sheet falls, so its title never changes on the way out.
  const [request, setRequest] = useState<NewTopicRequest | null>(null);
  const [open, setOpenState] = useState(false);
  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const anchorRef = useRef<HTMLElement | null>(null);
  // Set when closing leads somewhere else, so focus does not go back to the ＋.
  const leavingRef = useRef(false);

  const partners = useMemo(
    () => (canManage ? botsInFixedOrder(bots).filter((bot) => !(bot.builtin && mainBotUnavailable)) : []),
    [bots, canManage, mainBotUnavailable],
  );
  const partnersUnknown = canManage && !loaded;
  const canNewProject = offerNewProject && canCreateLocalProject(capabilities);

  useHoldTopicList(open);

  const setOpen = useCallback(
    (next: NewTopicRequest | null) => {
      if (next) setRequest(next);
      setOpenState(next !== null);
      onOpenChange?.(next ? next.project?.id ?? null : undefined);
    },
    [onOpenChange],
  );

  const enter = useCallback(
    (partner: string | null, project: NewTopicRequest['project']) => {
      const authorization = authorizeRouteAction();
      if (!authorization) return;
      leavingRef.current = true;
      // The sheet/popover lets go of focus first, then the shield + carrier takes focus within
      // the tap itself: iOS raises the keyboard at no other time, and on every device it shields
      // the old chat and buffers typed text until the new topic's input mounts.
      flushSync(() => setOpen(null));
      const pending = api
        ? startPendingTopicCreate({
            api,
            partner,
            projectId: project?.id ?? null,
            fallbackError: t('newSession.createFailed'),
            partnerGoneError: t('topics.new.partnerGone'),
          })
        : null;
      const target = pending
        ? `/chat/${encodeURIComponent(pending.id)}`
        : newTopicPath({ partner, projectId: project?.id ?? null });
      carrySoftKeyboard({
        targetKey: pending?.id ?? null,
        onAbandon: pending
          ? (text) => seedPendingTopicCarriedDraft(pending.id, text, api)
          : undefined,
      });
      try {
        onLeave?.();
        authorization.runNavigation(() => navigate(target));
      } catch (err) {
        abandonCarriedKeyboard();
        throw err;
      }
    },
    [api, authorizeRouteAction, navigate, onLeave, setOpen, t],
  );

  useImperativeHandle(
    ref,
    () => ({
      open: (next) => {
        if (open && next.anchor && next.anchor === anchorRef.current) {
          setOpen(null);
          return;
        }
        leavingRef.current = false;
        anchorRef.current = next.anchor ?? null;
        // Preload the ordinary ChatPage ahead of the tap.
        void import('../ChatPage').catch(() => undefined);
        const offersProject = canNewProject && next.project === null;
        if (offersProject) void LazyNewProjectDialog.preload().catch(() => undefined);
        if (partners.length === 0 && !partnersUnknown && !offersProject) enter(null, next.project);
        else setOpen(next);
      },
    }),
    [canNewProject, enter, open, partners.length, partnersUnknown, setOpen],
  );

  const close = useCallback(() => setOpen(null), [setOpen]);
  useSheetBackClose(presentation === 'sheet' && open, close);

  const project = request?.project ?? null;
  const title = project ? t('topics.new.inProject', { name: project.display_name }) : t('topics.new.withWhom');
  const startNewProject = () => {
    leavingRef.current = true;
    close();
    setNewProjectOpen(true);
  };

  const body = (
    <>
      <PickerFaces
        label={title}
        faceSize={FACE_SIZE[presentation]}
        partners={partners}
        unknown={partnersUnknown}
        displayName={displayName}
        onPick={(partner) => enter(partner, project)}
      />
      {canNewProject && project === null ? (
        <>
          <div className="h-px bg-border" />
          <button
            type="button"
            data-new-topic-project-row=""
            onClick={startNewProject}
            className={clsx(
              // The row's own padding is for the finger: what is drawn stands where the sheet's gap puts it.
              'flex items-center rounded-lg text-left text-sm text-foreground transition hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              presentation === 'sheet' ? '-my-3 gap-3 px-1 py-3' : '-m-1.5 gap-2 p-1.5',
            )}
          >
            <FolderPlus className={clsx('shrink-0 text-muted', presentation === 'sheet' ? 'size-5' : 'size-4')} aria-hidden />
            <span className="min-w-0 flex-1 truncate">{t('topics.plus.newProject')}</span>
          </button>
        </>
      ) : null}
    </>
  );

  const onCloseAutoFocus = (event: Event) => {
    event.preventDefault();
    // Only focus that has nowhere to be goes back to the ＋: he may be typing elsewhere by now, or have
    // opened another ＋, which this one's fading out must not close.
    const focused = document.activeElement;
    if (leavingRef.current || (focused && focused !== document.body)) return;
    if (anchorRef.current?.isConnected) anchorRef.current.focus();
  };

  return (
    <>
      {presentation === 'sheet' ? (
        <Dialog open={open} onOpenChange={(next) => { if (!next) close(); }}>
          <DialogContent
            data-new-topic-picker=""
            // The drawn sheet: a light veil, and closed by a tap outside, a pull down or Back. The
            // close button stays for a screen reader only.
            overlayClassName="bg-background/60 backdrop-blur-none"
            className="max-w-sm gap-4 bg-surface max-md:rounded-t-3xl max-md:px-4 max-md:pb-[calc(1.5rem+env(safe-area-inset-bottom))] max-md:pt-3 [&>button]:sr-only"
            aria-describedby={undefined}
            closeLabel={t('common.close')}
            onCloseAutoFocus={onCloseAutoFocus}
          >
            <DialogTitle className="truncate pr-0 text-base font-semibold leading-snug">{title}</DialogTitle>
            <div className="flex flex-col gap-4">{body}</div>
          </DialogContent>
        </Dialog>
      ) : (
        <Popover open={open} onOpenChange={(next) => { if (!next) close(); }}>
          <PopoverAnchor virtualRef={anchorRef as React.RefObject<HTMLElement>} />
          <PopoverContent
            data-new-topic-picker=""
            data-settings-interaction-owner="true"
            align="end"
            collisionPadding={8}
            aria-label={title}
            className="flex w-72 max-w-[calc(100vw-1rem)] flex-col gap-3 rounded-xl p-3"
            onCloseAutoFocus={onCloseAutoFocus}
            onInteractOutside={(event) => {
              // The ＋ itself closes it with its own click.
              if (event.target instanceof Node && anchorRef.current?.contains(event.target)) event.preventDefault();
            }}
          >
            <h2 className="truncate text-xs font-semibold text-muted">{title}</h2>
            {body}
          </PopoverContent>
        </Popover>
      )}

      {newProjectOpen ? (
        <LazyNewProjectDialog
          onClose={() => setNewProjectOpen(false)}
          onCreated={(created) => {
            setNewProjectOpen(false);
            commitOwnAction({ project: created.id });
            onProjectCreated?.(created);
          }}
        />
      ) : null}
    </>
  );
});

function PickerFaces({
  label,
  faceSize,
  partners,
  unknown,
  displayName,
  onPick,
}: {
  label: string;
  faceSize: number;
  partners: readonly Bot[];
  unknown: boolean;
  displayName: (bot: Bot) => string;
  onPick: (partner: string | null) => void;
}) {
  const { t } = useTranslation();
  const facesRef = useRef<Array<HTMLButtonElement | null>>([]);
  const faces: Array<{ handle: string | null; name: string; face: React.ReactNode }> = [
    ...partners.map((bot) => {
      const name = displayName(bot);
      return { handle: bot.handle, name, face: <BotAvatar avatar={bot.avatar} name={name} size={faceSize} /> };
    }),
    { handle: null, name: t('topics.new.temporary'), face: <NeutralAgentFace size={faceSize} /> },
  ];

  const large = faceSize === FACE_SIZE.sheet;
  const step = (from: number, delta: number) => facesRef.current[(from + delta + faces.length) % faces.length]?.focus();

  return (
    <div role="group" aria-label={label} className={clsx('grid grid-cols-5 gap-x-1', large ? 'gap-y-4' : 'gap-y-1')}>
      {/* Their places are kept while the partners are read, so no face moves under the finger. */}
      {unknown
        ? Array.from({ length: 3 }, (_, index) => (
          <span key={index} aria-hidden="true" data-new-topic-face-pending="" className={clsx('flex flex-col items-center', large ? 'gap-1.5' : 'gap-1')}>
            <span style={{ width: faceSize, height: faceSize }} className="animate-pulse rounded-full bg-wash motion-reduce:animate-none" />
            <span className="h-4 w-10 animate-pulse rounded bg-wash motion-reduce:animate-none" />
          </span>
        ))
        : faces.map((entry, index) => (
          <button
            key={entry.handle ?? ':temporary'}
            ref={(node) => {
              facesRef.current[index] = node;
            }}
            type="button"
            data-new-topic-with={entry.handle ?? ''}
            onClick={() => onPick(entry.handle)}
            onKeyDown={(event) => {
              const delta = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
              if (delta === 0) return;
              event.preventDefault();
              step(index, delta);
            }}
            className={clsx(
              'flex min-w-0 flex-col items-center rounded-lg transition-opacity hover:opacity-80 active:opacity-70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              large ? 'gap-1.5' : 'gap-1',
            )}
          >
            {entry.face}
            <span
              className={clsx(
                'text-center text-xs text-foreground',
                // The temporary Agent's name is never cut: where it is too long for its place, on two lines.
                entry.handle !== null ? 'w-full truncate' : large ? 'w-full' : 'w-full leading-tight',
              )}
            >
              {entry.name}
            </span>
          </button>
        ))}
    </div>
  );
}
