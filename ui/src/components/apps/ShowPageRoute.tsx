import { useEffect, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, MonitorX, PinOff } from 'lucide-react';

import { useApi } from '../../context/ApiContext';
import { useDock } from '../../context/DockContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useAppLaunch } from '../../apps/useAppLaunch';
import { sessionChatPath, showPageEmbeddedPath, showPagePrivatePath } from '../../apps/showPageAvatar';
import { useIsDesktop } from '../../lib/useIsDesktop';
import { Button } from '../ui/button';
import { ShowPageAnnotateControl } from '../workbench/ShowPageAnnotateControl';
import { ShowPageLaunchControl } from '../workbench/ShowPageLaunchControl';
import { ShowPageShareControl } from '../workbench/ShowPageShareControl';
import { isShowPageGone } from './showPageWindowState';
import { useShowPageAnnotation } from '../workbench/useShowPageAnnotation';

// The `/apps/show/:sessionId` route — a pinned Show Page opened as an app on the
// current surface. Desktop keeps windows (mirrors LibraryRoute): focus an
// existing Show Page window for this session, else open one, then hand back to
// the workbench canvas. Mobile has no window layer, so it renders the page
// full-screen inside the AppShell chrome, framing the authed /show/<id>/ surface
// with a back affordance — the same private, same-origin-trusted surface the
// desktop window uses. Opening only READS: a missing/archived page shows a
// friendly placeholder, never a dead frame or an auto-created page.

export const ShowPageRoute: React.FC = () => {
  const { sessionId = '' } = useParams();
  const isDesktop = useIsDesktop();
  const launchApp = useAppLaunch('show-route');
  const navigate = useNavigate();
  const handledRef = useRef(false);

  // Desktop: open (or focus) the Show Page window for this session and hand back
  // to the canvas. Guarded so the effect runs once even as window state ticks.
  //
  // This runs whether or not the surface is the live one, and it has to. This
  // route is a command, not a place: it is lazily loaded, so Settings can take
  // the foreground before its chunk arrives, and a command held back is a
  // command that fires later — after the user has asked for something else.
  // Running it now is safe in both halves. `useWindowManager` withholds the
  // foreground announcement from a retired surface, so the window opens and
  // waits behind Settings instead of evicting it, and the redirect is diverted
  // to that surface's `inactiveReplace`, which moves the retained origin here
  // so leaving Settings lands on the canvas rather than back on this command.
  useEffect(() => {
    if (!isDesktop || handledRef.current || !sessionId) return;
    handledRef.current = true;
    void launchApp({ appId: 'showpage', sessionId }).then((outcome) => { if (outcome !== 'stale' && outcome !== 'unknown') navigate('/', { replace: true }); });
  }, [isDesktop, sessionId, launchApp, navigate]);

  if (isDesktop) return null; // transient: the effect hands back to the workbench canvas
  // Key by sessionId: React Router keeps this route element mounted across param
  // changes, so remount on a new session to reset loading state + title — a fresh
  // fetch with no stale title or missing/archived frame from the previous page.
  return <MobileShowPage key={sessionId} sessionId={sessionId} />;
};

// Full-screen mobile body: it owns the viewport below the safe-area inset, so
// AppShell withdraws its brand header, page padding, and bottom navigation.
const MobileShowPage: React.FC<{ sessionId: string }> = ({ sessionId }) => {
  const { t } = useTranslation();
  const api = useApi();
  const navigate = useNavigate();
  const { unpin, canEdit: dockCanEdit } = useDock();
  const canEditDock = dockCanEdit !== false;
  const { capabilities } = useInstanceAuthorization();

  const [state, setState] = useState<'loading' | 'ready' | 'missing'>(sessionId ? 'loading' : 'missing');
  const [title, setTitle] = useState('');
  const [annotateOpen, setAnnotateOpen] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);

  // Read the session once (error-suppressed — a gone session must NOT toast) to
  // upgrade the header to the LIVE title and to detect missing/archived, exactly
  // like the desktop Show Page window body.
  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    api
      .getSession(sessionId, { cache: true, handleError: false })
      .then((session) => {
        if (cancelled) return;
        if (!session || typeof session.id !== 'string' || isShowPageGone(session.id, session.status === 'archived')) {
          setState('missing');
          return;
        }
        setState('ready');
        const live = (session.title ?? '').trim();
        if (live) setTitle(live);
      })
      .catch(() => {
        if (!cancelled) setState('missing');
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, api]);

  const label = title || t('apps.showPage.label');
  const missing = !sessionId || state === 'missing';
  const src = missing ? null : showPageEmbeddedPath(showPagePrivatePath(sessionId));
  const {
    state: annotationState,
    setIframe,
    handleIframeLoad,
    handleShortcutKeyDown,
    enable: enableAnnotation,
    disable: disableAnnotation,
    setMode: setAnnotationMode,
  } = useShowPageAnnotation(src);

  return (
    <div
      className="flex h-full min-h-0 w-full flex-col overflow-hidden bg-background pb-[env(safe-area-inset-bottom)] pt-[env(safe-area-inset-top)]"
      onKeyDown={handleShortcutKeyDown}
    >
      <header className="flex shrink-0 items-center gap-3 border-b border-border bg-surface/70 px-4 py-2.5 backdrop-blur">
        <Button
          type="button"
          variant="outline"
          size="icon"
          onClick={() => navigate(-1)}
          aria-label={t('common.back')}
          className="size-7 shrink-0"
        >
          <ArrowLeft className="size-3.5" />
        </Button>
        <span className="min-w-0 flex-1 truncate text-[14px] font-semibold text-foreground">{label}</span>
        {state === 'ready' && (
          <div className="ml-auto flex shrink-0 items-center gap-1.5">
            {capabilities.can_chat && (
              <ShowPageAnnotateControl
                state={annotationState}
                onEnable={enableAnnotation}
                onDisable={disableAnnotation}
                onSetMode={setAnnotationMode}
                onPopoverOpenChange={setAnnotateOpen}
              />
            )}
            <ShowPageLaunchControl
              sessionId={sessionId}
              title={title || null}
              showPageMode
              busy={false}
              onToggle={() => navigate(sessionChatPath(sessionId, { showChat: true }))}
              onPrepareLaunch={async () => true}
            />
            {capabilities.can_use_show_pages && (
              <ShowPageShareControl
                sessionId={sessionId}
                showRoute={showPagePrivatePath(sessionId)}
                canManageInstance={capabilities.can_manage_instance}
                canPinToDock={capabilities.can_chat}
                onOpenChange={setShareOpen}
              />
            )}
          </div>
        )}
      </header>

      {missing ? (
        <div className="grid flex-1 place-items-center px-6 text-center">
          <div className="flex max-w-[320px] flex-col items-center gap-3">
            <span className="grid size-12 place-items-center rounded-2xl border border-edge bg-foreground/[0.03] text-muted shadow-elevation-0">
              <MonitorX className="size-6" />
            </span>
            <div className="space-y-1">
              <div className="text-[14px] font-semibold text-foreground">{t('apps.showPage.missingTitle')}</div>
              <p className="text-[12.5px] leading-relaxed text-muted">{t('apps.showPage.missingBody')}</p>
            </div>
            {sessionId && canEditDock && (
              <button
                type="button"
                onClick={() => {
                  void unpin(sessionId);
                  navigate(-1);
                }}
                className="mt-1 inline-flex items-center gap-1.5 rounded-lg border border-edge px-3 py-1.5 text-[12.5px] font-medium text-foreground transition bg-field hover:bg-field-hover active:bg-field-hover"
              >
                <PinOff className="size-3.5" />
                {t('apps.showPage.unpin')}
              </button>
            )}
          </div>
        </div>
      ) : (
        // Sandbox copied verbatim from the desktop Show Page window / ChatPage: the
        // workbench Show Page frame is intentionally same-origin-trusted — not hardened.
        <iframe
          ref={setIframe}
          onLoad={handleIframeLoad}
          title={t('chat.showPage.title')}
          data-avibe-show-session={sessionId}
          src={src ?? undefined}
          sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-modals allow-downloads"
          allow="clipboard-write"
          className={`min-h-0 w-full flex-1 border-0 bg-background${annotateOpen || shareOpen ? ' pointer-events-none' : ''}`}
        />
      )}
    </div>
  );
};
