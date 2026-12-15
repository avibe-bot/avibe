import { Suspense, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { AlertTriangle, ChevronRight, Loader2, RotateCcw, RotateCw } from 'lucide-react';

import { useApi } from '../../context/ApiContext';
import { useBots } from '../../context/BotsContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useOpenNewSessionSheet } from '../../context/NewSessionSheetContext';
import { useWorkbenchProjectsTree } from '../../context/WorkbenchProjectsContext';
import { parseServerLocalizedRejection, selectApiErrorFields } from '../../context/apiErrorParse';
import { apiFetch } from '../../lib/apiFetch';
import { MAIN_BOT_SESSION_ID, botSessionPath } from '../../lib/bots';
import { isChunkLoadError } from '../../lib/chunkLoadError';
import { reportNativePageReloadReason } from '../../lib/native';
import { sortProjectsByRecent } from '../../lib/projectOrder';
import { useRouteSurfaceActive } from '../../lib/routeSurfaceActivity';
import { settingsOverlayContinuationState } from '../../lib/settingsOverlay';
import { LazyHomeGuide } from '../../routePages';
import { MODEL_HUB_SETTINGS_PATH } from '../settings/models/modelHubRoutes';
import { Button } from '../ui/button';
import { ErrorBoundary } from '../ui/error-boundary';
import { AgentRoutePicker } from '../workbench/AgentRoutePicker';
import { Composer, type ComposerAttachment, type ComposerHandle } from '../workbench/Composer';
import { HomeAsks } from './HomeAsks';
import { useHomeAsks } from './homeCopy';
import { HomeGreeting } from './HomeGreeting';
import { HomeLayout } from './HomeLayout';
import { useMainBotRoute, useNoModel } from './useMainBot';

const MAIN_BOT_PATH = botSessionPath({ session_id: MAIN_BOT_SESSION_ID });

function HomeGuideChunkLoadFallback({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  const [reloading, setReloading] = useState(false);
  const reload = () => {
    if (reloading) return;
    setReloading(true);
    reportNativePageReloadReason('error_reload');
    window.location.reload();
  };
  return (
    <div
      role="alert"
      className="flex w-full flex-col gap-3 rounded-2xl border border-gold/40 bg-surface px-4 py-3 shadow-elevation-0 sm:flex-row sm:items-center sm:justify-between"
    >
      <div className="flex min-w-0 items-start gap-3">
        <span
          className="mt-0.5 grid size-8 shrink-0 place-items-center rounded-lg bg-gold-soft text-gold-ink"
          aria-hidden="true"
        >
          <AlertTriangle className="size-4" />
        </span>
        <div className="min-w-0 flex-1">
          <p className="text-sm font-semibold text-foreground">{t('errorBoundary.chunkLoadTitle')}</p>
          <p className="mt-0.5 text-xs text-muted">{t('errorBoundary.chunkLoadBody')}</p>
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-2 pl-11 sm:pl-0">
        <Button type="button" size="sm" variant="outline" className="gap-1.5" onClick={onRetry} disabled={reloading}>
          <RotateCcw className="size-3.5" />
          {t('errorBoundary.retry')}
        </Button>
        <Button
          type="button"
          size="sm"
          variant="brand"
          className="gap-1.5"
          onClick={reload}
          disabled={reloading}
          aria-busy={reloading}
        >
          {reloading ? <Loader2 className="size-3.5 animate-spin" /> : <RotateCw className="size-3.5" />}
          {t(reloading ? 'errorBoundary.reloading' : 'errorBoundary.reload')}
        </Button>
      </div>
    </div>
  );
}

/**
 * The Owner's home (ui/design: home/home/a-new-desktop … c-ready-phone; unavailable:
 * home/main-bot-unavailable/invalid-desktop … archived-phone): the group whose last block
 * is a composer addressed to the main Bot, with no project to pick. Sending is a message in the main
 * Bot's conversation, and the home opens that conversation once the message is in. Its route is the
 * one the conversation's own picker shows: the Agent is the Bot's, so only the model and effort move.
 *
 * When the owner's Bot roster (`BotsProvider.mainBotUnavailable`, the single source shared with
 * `BotStrip`, `BotSwitch`, and `WorkbenchMobileTabBar`) reports that the main Bot cannot be opened,
 * the home replaces the main Bot surface and composer with one status line and no controls so a
 * person cannot compose into an unopened conversation.
 *
 * With no model one thing leads: the greeting introduces the Bot, the suggestions go quiet, and the
 * composer is disabled, offering "Add a model" where its route goes (Settings · Models).
 */
export function MainBotHome() {
  const { t } = useTranslation();
  const api = useApi();
  const navigate = useNavigate();
  const location = useLocation();
  const surfaceActive = useRouteSurfaceActive();
  const { capabilities } = useInstanceAuthorization();
  const { mainBot, mainBotUnavailable, displayName } = useBots();
  const openNewSessionSheet = useOpenNewSessionSheet();
  const unavailableMessageId = useId();
  const unavailable = Boolean(mainBotUnavailable);
  const { projects } = useWorkbenchProjectsTree();
  const composerRef = useRef<ComposerHandle>(null);
  const route = useMainBotRoute(!unavailable);
  // The main Bot's own Agent decides which backend has to supply its model.
  const backend = route.agent?.backend ?? route.session?.agent_backend ?? null;
  const noModel = useNoModel(backend, capabilities.can_manage_instance && !unavailable);
  // Shares the shell's cached `/api/version` read (10s TTL in ApiContext) so the feedback
  // draft names the instance version without adding a new request.
  const [instanceVersion, setInstanceVersion] = useState<string | null>(null);
  useEffect(() => {
    if (!unavailable) return;
    let active = true;
    void api.getVersion?.()
      .then((info) => {
        if (active && typeof info?.current === 'string' && info.current.trim()) {
          setInstanceVersion(info.current.trim().replace(/^v/i, ''));
        }
      })
      .catch(() => undefined);
    return () => { active = false; };
  }, [api, unavailable]);
  const name = mainBot ? displayName(mainBot) : t('bots.mainDefaultName');
  const recentProject = projects ? sortProjectsByRecent(projects)[0]?.display_name ?? null : null;
  const asks = useHomeAsks({ member: false, project: recentProject });

  const sendingRef = useRef(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A send whose outcome is unknown may already be in the conversation: the draft stays, and
  // sending it again waits until the user has looked.
  const [uncertain, setUncertain] = useState(false);
  // Opening the conversation waits while Settings covers the home, as any navigation from it does.
  const [sent, setSent] = useState(false);
  useEffect(() => {
    if (surfaceActive && sent) navigate(MAIN_BOT_PATH);
  }, [navigate, sent, surfaceActive]);

  // Recover a failed LazyHomeGuide boundary when connectivity returns, when the user returns from
  // the Settings overlay, or on active home navigation — without extra renders while healthy or
  // hidden behind Settings.
  const guideFailureRef = useRef<'chunk' | 'other' | null>(null);
  const [guideRetryKey, setGuideRetryKey] = useState(0);
  const prevSurfaceActiveRef = useRef(surfaceActive);
  const prevLocationKeyRef = useRef(location.key);
  useEffect(() => {
    const onOnline = () => {
      if (guideFailureRef.current !== 'chunk') return;
      guideFailureRef.current = null;
      LazyHomeGuide.reset();
      setGuideRetryKey((count) => count + 1);
    };
    window.addEventListener('online', onOnline);
    return () => window.removeEventListener('online', onOnline);
  }, []);
  useEffect(() => {
    const wasActive = prevSurfaceActiveRef.current;
    prevSurfaceActiveRef.current = surfaceActive;
    const locationChanged = prevLocationKeyRef.current !== location.key;
    prevLocationKeyRef.current = location.key;
    if (surfaceActive && (!wasActive || locationChanged) && guideFailureRef.current) {
      guideFailureRef.current = null;
      LazyHomeGuide.reset();
      setGuideRetryKey((count) => count + 1);
    }
  }, [location.key, surfaceActive]);

  const send = async (
    text: string,
    attachments: ComposerAttachment[] = [],
    _references?: unknown,
    metadata?: Record<string, unknown>,
  ): Promise<boolean> => {
    const ready = attachments.filter((attachment) => attachment.status === 'ready');
    if ((!text.trim() && ready.length === 0) || sendingRef.current) return false;
    sendingRef.current = true;
    setSending(true);
    setError(null);
    try {
      const content = ready.length > 0
        ? {
            text,
            attachments: ready.map(({ token, name: fileName, mime, size, kind, url, width, height }) => ({
              token, name: fileName, mime, size, kind, url, width, height,
            })),
          }
        : undefined;
      let response: Response;
      try {
        response = await apiFetch(`/api/sessions/${encodeURIComponent(MAIN_BOT_SESSION_ID)}/messages`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text, ...(content ? { content } : {}), ...(metadata ? { metadata } : {}) }),
        });
      } catch {
        setUncertain(true);
        setError(t('bots.conversation.sendStatusUnknown', { name }));
        return false;
      }
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        // Only a proven refusal frees the draft for another try; a timeout after the controller
        // took the message (`dispatch_pending`), a 5xx, or anything else may already be in the
        // conversation, so it is treated like a lost response (the same rule as useNewSession).
        const refused = body?.state === 'retired'
          || ([400, 403, 404, 409, 422].includes(response.status) && body?.dispatch_error !== 'dispatch_pending');
        if (!refused) {
          setUncertain(true);
          setError(t('bots.conversation.sendStatusUnknown', { name }));
          return false;
        }
        const localized = parseServerLocalizedRejection(body);
        if (localized) {
          setError(localized.message);
        } else {
          const parsed = body ? selectApiErrorFields(body, `HTTP ${response.status}`) : null;
          setError(
            parsed
              ? parsed.code ? t(`errors.${parsed.code}`, { defaultValue: parsed.fallback }) : parsed.fallback
              : `HTTP ${response.status}`,
          );
        }
        return false;
      }
      setSent(true);
      return true;
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };

  if (mainBotUnavailable) {
    const openFeedback = () => {
      if (!openNewSessionSheet) return;
      const draft = instanceVersion
        ? t('workbench.home.mainBotUnavailableFeedbackDraft', {
            code: mainBotUnavailable,
            version: instanceVersion,
          })
        : t('workbench.home.mainBotUnavailableFeedbackDraftNoVersion', {
            code: mainBotUnavailable,
          });
      openNewSessionSheet({ draft });
    };
    // ui/design: home/main-bot-unavailable/invalid-desktop … feedback-sheet-no-version-phone
    return (
      <HomeLayout>
        <div className="flex flex-col items-center gap-4 rounded-2xl border border-edge bg-surface px-6 py-6 text-center shadow-elevation-0">
          <p id={unavailableMessageId} className="text-sm text-muted">
            {t('workbench.home.mainBotUnavailable')}
          </p>
          {openNewSessionSheet && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              aria-describedby={unavailableMessageId}
              onClick={openFeedback}
            >
              {t('workbench.home.mainBotUnavailableFeedback')}
            </Button>
          )}
        </div>
      </HomeLayout>
    );
  }

  const addModel = () => navigate(MODEL_HUB_SETTINGS_PATH, { state: settingsOverlayContinuationState(location) });
  const session = route.session;
  return (
    <HomeLayout>
      <HomeGreeting bot={mainBot} name={name} introduce={noModel} />
      <ErrorBoundary
        variant="inline"
        resetKeys={[guideRetryKey]}
        onError={(caught) => {
          guideFailureRef.current = isChunkLoadError(caught) ? 'chunk' : 'other';
          LazyHomeGuide.reset();
        }}
        fallback={({ error: caught, reset }) => (
          isChunkLoadError(caught) ? (
            <HomeGuideChunkLoadFallback
              onRetry={() => {
                guideFailureRef.current = null;
                LazyHomeGuide.reset();
                reset();
              }}
            />
          ) : null
        )}
      >
        <Suspense fallback={null}>
          <LazyHomeGuide owner noModel={noModel} name={name} onAsk={(ask) => composerRef.current?.setDraft(ask)} />
        </Suspense>
      </ErrorBoundary>
      <HomeAsks asks={asks} quiet={noModel} onAsk={(ask) => composerRef.current?.setDraft(ask)} />
      <div className="flex flex-col gap-2">
        <Composer
          ref={composerRef}
          layout="stacked"
          sessionId={MAIN_BOT_SESSION_ID}
          onSend={send}
          disabled={noModel || sending}
          sendDisabled={uncertain}
          placeholder={noModel ? t('workbench.home.noModelPlaceholder') : t('workbench.home.placeholder', { name })}
          holdPlaceholder={noModel ? undefined : t('voice.composer.botPlaceholder', { name })}
          voiceTarget={{ name, avatar: mainBot?.avatar ?? null }}
          actions={noModel ? (
            <Button type="button" variant="text" size="compact" onClick={addModel}>
              {t('workbench.home.addModel')}
              <ChevronRight />
            </Button>
          ) : session && (
            <AgentRoutePicker
              presentation="compact"
              agentLocked
              value={session}
              agents={route.agent ? [route.agent] : []}
              onChange={route.change}
              saving={route.saving}
              allowedBackends={session.agent_backend ? [session.agent_backend] : undefined}
              align="end"
              triggerClassName="max-w-[min(60vw,360px)]"
              speed={session.speed ?? null}
              onSpeedChange={(speed) => route.change({ speed })}
              shortcutEnabled={surfaceActive && !noModel && !sending}
              onReturnFocus={() => composerRef.current?.focusInput()}
            />
          )}
        />
        {error && (
          <div role="alert" className="break-words rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
            {error}
            {uncertain && (
              <Link className="ml-2 underline underline-offset-2" to={MAIN_BOT_PATH}>
                {t('newSession.inspectSession')}
              </Link>
            )}
          </div>
        )}
      </div>
    </HomeLayout>
  );
}
