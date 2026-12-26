import { useApi } from '../../context/ApiContext';
import { ShowPageAnnotationHost } from '../workbench/ShowPageAnnotationHost';
import { showPageWindowSource, showPageWindowStatusAfterRead, showPageWindowTitle, type ShowPageWindowStatus } from './showPageWindowState';
import { isNativeAppWindow } from '../../lib/desktopShell';
import { useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useLocation, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { APP_REGISTRY, type AppId } from '../../apps/registry';
import { appBodyParams, requestNativeWindowClose } from '../../apps/appLaunchProtocol';
import {
  WindowManagerActionsContext,
  WindowManagerContext,
  type WindowManagerActions,
  type WindowManagerValue,
} from '../../context/WindowManagerContext';
import { useAppLaunchSnapshot } from '../../apps/useAppLaunchSnapshot';
import { useStandaloneAppTab } from '../../context/StandaloneAppTabContext';
import { AppsEditorPage } from '../workbench/AppsEditorPage';
import { useIsDesktop } from '../../lib/useIsDesktop';
import { NativeShowShareEntry } from './NativeShowShareEntry';
import { PhoneAppPage } from './PhoneAppPage';

// Reuses the shipped App bodies inside the shell's transient manager. The body
// stays mounted under fallback windows, so its editor buffers/terminals survive.
export function StandaloneAppRoute({ appId, children }: { appId: AppId; children?: ReactNode }) {
  const standalone = useStandaloneAppTab();
  const isDesktop = useIsDesktop();
  const snapshot = useAppLaunchSnapshot();
  const location = useLocation();
  const { sessionId } = useParams();
  const launch = snapshot?.appId === appId ? snapshot : null;
  const params = useMemo(() => launch ? appBodyParams(launch) : {
    ...(typeof location.state === 'object' && location.state ? location.state : {}),
    ...(sessionId ? { sessionId } : {}),
    launchRequestId: location.key,
  }, [launch, location.key, location.state, sessionId]);
  if ((!standalone || (!isNativeAppWindow() && (appId === 'files' || appId === 'terminal'))) && children) return children;
  if (appId === 'editor') return <AppsEditorPage launchParams={params} />;
  const definition = APP_REGISTRY[appId];
  const Body = definition.Component;
  if (appId === 'showpage') {
    const windowId = launch?.windowId ?? 'route-showpage';
    return <NativeWindowCloseScope windowId={windowId}><StandaloneShowBody key={sessionId} windowId={windowId} params={params} /></NativeWindowCloseScope>;
  }
  const windowId = launch?.windowId ?? `route-${appId}`;
  const body = <Body windowId={windowId} params={params} />;
  return <NativeWindowCloseScope windowId={windowId}>
    {!standalone && !isDesktop
      ? <PhoneAppPage appId={appId}>{body}</PhoneAppPage>
      : <div className="h-full min-h-0 w-full overflow-hidden bg-surface" data-theme={definition.lockTheme}>{body}</div>}
  </NativeWindowCloseScope>;
}

// A body here IS its native window, which the in-page manager does not own: a
// body closing its own window id gets the native window's ordinary close, whose
// unsaved-state question replaces the in-page confirm. Every other id, and every
// surface that is not a native App window, keeps the in-page manager.
function NativeWindowCloseScope({ windowId, children }: { windowId: string; children: ReactNode }) {
  const actions = useContext(WindowManagerActionsContext);
  const manager = useContext(WindowManagerContext);
  const overriddenActions = useMemo<WindowManagerActions | null>(() => actions && isNativeAppWindow() ? {
    ...actions,
    confirmClose: (id: string) => id === windowId || actions.confirmClose(id),
    close: (id: string) => {
      if (id !== windowId || !requestNativeWindowClose()) actions.close(id);
    },
  } : actions, [actions, windowId]);
  const value = useMemo<WindowManagerValue | null>(() => {
    if (!manager || !isNativeAppWindow()) return manager;
    const base = overriddenActions ?? manager;
    return {
      announceForeground: base.announceForeground,
      openApp: base.openApp,
      close: (id: string) => {
        if (id !== windowId || !requestNativeWindowClose()) manager.close(id);
      },
      focus: base.focus,
      focusCanvas: base.focusCanvas,
      minimize: base.minimize,
      restore: base.restore,
      toggleMaximize: base.toggleMaximize,
      setBounds: base.setBounds,
      setTitle: base.setTitle,
      setParams: base.setParams,
      setCloseGuard: base.setCloseGuard,
      setStateProvider: base.setStateProvider,
      markClosing: base.markClosing,
      confirmClose: (id: string) => id === windowId || manager.confirmClose(id),
      setGestureActive: base.setGestureActive,
      get windows() {
        return manager.windows;
      },
      get focusedId() {
        return manager.focusedId;
      },
      get gestureActive() {
        return manager.gestureActive;
      },
    };
  }, [manager, overriddenActions, windowId]);
  return (
    <WindowManagerActionsContext.Provider value={overriddenActions}>
      <WindowManagerContext.Provider value={value}>{children}</WindowManagerContext.Provider>
    </WindowManagerActionsContext.Provider>
  );
}

function StandaloneShowBody({ windowId, params }: { windowId: string; params: Record<string, unknown> }) {
  const api = useApi();
  const { t } = useTranslation();
  const sessionId = typeof params.sessionId === 'string' ? params.sessionId : '';
  const [status, setStatus] = useState<ShowPageWindowStatus>('loading');
  const [archived, setArchived] = useState(false);
  const [revalidateVersion, setRevalidateVersion] = useState(0);
  // The Show's title as last read or renamed. A read sets it only if no rename arrived while it was in
  // flight: its answer may predate that rename.
  const [showTitle, setShowTitle] = useState<string | null | undefined>(undefined);
  const renames = useRef(0);
  // The same lifecycle source as the Workbench's Show windows: withdraw the
  // frame while the session is archived, revive it on `restored`, and re-read
  // on every (re)connect to close any gap the stream missed.
  useEffect(() => api.connectWorkbenchEvents({
    onConnected: () => setRevalidateVersion((version) => version + 1),
    onSessionActivity: (data) => {
      if (data.session_id !== sessionId) return;
      if (data.event === 'archived') setArchived(true);
      else if (data.event === 'restored') {
        setArchived(false);
        setRevalidateVersion((version) => version + 1);
      } else if (data.event === 'updated' && Object.prototype.hasOwnProperty.call(data, 'title')) {
        renames.current += 1;
        setShowTitle(data.title ?? null);
      }
    },
  }), [api, sessionId]);
  useEffect(() => {
    let live = true;
    const renamesBefore = renames.current;
    void api.getSessionResult(sessionId).then((result) => {
      if (!live) return;
      setStatus((current) => showPageWindowStatusAfterRead(current, result));
      if (result.session && renames.current === renamesBefore) setShowTitle(result.session.title ?? null);
    }).catch(() => { if (live) setStatus((current) => showPageWindowStatusAfterRead(current, { status: null, session: null })); });
    return () => { live = false; };
  }, [api, revalidateVersion, sessionId]);
  const Body = APP_REGISTRY.showpage.Component;
  // A native Show window has no web title bar: its share entry is the shell's title-bar button.
  const native = isNativeAppWindow();
  // Its title is the shell's, which follows this document's title: the Show's own, kept current.
  const title = showPageWindowTitle(showTitle, params.title, t('chat.untitled'));
  useEffect(() => {
    if (native && title) document.title = title;
  }, [native, title]);
  return <ShowPageAnnotationHost src={showPageWindowSource(sessionId, status, archived, params.path)}>
    {native ? <div className="relative h-full w-full">
      <Body windowId={windowId} params={params} />
      <NativeShowShareEntry sessionId={sessionId} />
    </div> : <Body windowId={windowId} params={params} />}
  </ShowPageAnnotationHost>;
}
