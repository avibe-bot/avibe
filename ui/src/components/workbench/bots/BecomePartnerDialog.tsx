// An ordinary chat becomes a partner in place: the dialog asks for the name alone. Face, role and
// handle take their defaults and can be changed later in "Edit profile", as with every partner.
// The shell matches `BotProfileDialog`, so the two read as one family. `stage` is for design frames.
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Info, Loader2 } from 'lucide-react';

import { useBots } from '../../../context/BotsContext';
import { useToast } from '../../../context/ToastContext';
import { useWorkbenchProjectsTree } from '../../../context/WorkbenchProjectsContext';
import { getPermissions, PermissionsApiError } from '@/features/permissions/api';
import { normalizeAccessRole } from '@/features/permissions/policy';
import type { BotLimit } from '@/lib/bots';
import { errorMessage } from '@/lib/errorMessage';

const DEFAULT_MAX_BOTS = 8;
import { BotAvatar } from '../../ui/bot-avatar';
import { Button } from '../../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../../ui/dialog';
import { Input } from '../../ui/input';

export interface BecomePartnerStage {
  name?: string;
  /** The last place was taken a moment ago, elsewhere. */
  refused?: boolean;
  failed?: boolean;
  /** Whether this Avibe has Viewers who would see the chat's history. */
  viewers?: boolean;
}

export const BecomePartnerDialog: React.FC<{
  /** The chat it is asked for; null keeps the dialog shut. */
  session: { id: string; project_id?: string | null } | null;
  onOpenChange: (open: boolean) => void;
  onBecome?: (name: string) => Promise<void>;
  stage?: BecomePartnerStage;
}> = ({ session, onOpenChange, onBecome, stage }) => {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const { limit, atLimit, mainBot, displayName, afterWrite } = useBots();
  const { projects } = useWorkbenchProjectsTree();
  const [name, setName] = useState(stage?.name ?? '');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(stage?.failed ? t('bots.fromChat.failed') : null);
  // Server refused for want of a place while the roster still read as `refusedAt.limit`.
  // Clears automatically once the next roster read arrives with room free (matching BotProfileDialog).
  const [refusedAt, setRefusedAt] = useState<{ limit: BotLimit | null; fallback: BotLimit } | null>(null);
  const [resolvedViewers, setResolvedViewers] = useState<{
    sessionId: string;
    state: 'yes' | 'no' | 'unknown';
  } | null>(null);
  const limitRef = useRef(limit);
  useEffect(() => {
    limitRef.current = limit;
  }, [limit]);

  const sessionId = session?.id ?? null;
  const stageViewerState = stage ? (stage.viewers ? 'yes' : 'no') : null;
  useEffect(() => {
    if (sessionId === null || stageViewerState !== null) return;
    let cancelled = false;
    void getPermissions()
      .then((response) => {
        if (cancelled) return;
        const instance = response.projection?.instance;
        const entries = response.projection?.access?.entries;
        if (response.offline || response.source !== 'live' || !instance || !Array.isArray(entries)) {
          setResolvedViewers({ sessionId, state: 'unknown' });
          return;
        }
        const hasViewers =
          instance.access_mode === 'public'
          || entries.some((entry) => normalizeAccessRole(entry.role) === 'viewer');
        setResolvedViewers({ sessionId, state: hasViewers ? 'yes' : 'no' });
      })
      .catch((caught) => {
        if (cancelled) return;
        if (caught instanceof PermissionsApiError && caught.code === 'permissions_not_paired') {
          setResolvedViewers({ sessionId, state: 'no' });
          return;
        }
        setResolvedViewers({ sessionId, state: 'unknown' });
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, stageViewerState]);

  const viewerState =
    stageViewerState
    ?? (sessionId !== null && resolvedViewers?.sessionId === sessionId ? resolvedViewers.state : 'unknown');
  const showViewerNotice = viewerState !== 'no';

  const project = session?.project_id ? projects?.find((each) => each.id === session.project_id)?.display_name ?? null : null;
  const mainName = mainBot ? displayName(mainBot) : t('bots.mainDefaultName');

  const refusalCurrent = refusedAt !== null && limit === refusedAt.limit;
  const placesTaken: BotLimit | null = stage?.refused
    ? { count: Math.max(limit?.count ?? DEFAULT_MAX_BOTS, limit?.max ?? DEFAULT_MAX_BOTS), max: limit?.max ?? DEFAULT_MAX_BOTS }
    : limit && (atLimit || refusalCurrent)
      ? { count: Math.max(limit.count, refusalCurrent ? limit.max : 0), max: limit.max }
      : refusalCurrent
        ? refusedAt.fallback
        : null;
  const blocked = placesTaken !== null;

  const submit = async () => {
    if (submitting || blocked) return;
    const trimmed = name.trim();
    setError(null);
    if (!trimmed) {
      setError(t('bots.fromChat.nameRequired'));
      return;
    }
    setSubmitting(true);
    try {
      await onBecome?.(trimmed);
      showToast(t('bots.fromChat.done', { name: trimmed }), 'success');
      onOpenChange(false);
    } catch (err) {
      const coded = err as { code?: unknown; details?: Record<string, unknown> } | null;
      const code = typeof coded?.code === 'string' ? coded.code : null;
      if (code === 'bot_limit_reached') {
        const rawMax = typeof coded?.details?.limit === 'number' ? coded.details.limit : (limitRef.current?.max ?? DEFAULT_MAX_BOTS);
        const rawCount = typeof coded?.details?.count === 'number' ? coded.details.count : rawMax;
        setRefusedAt({ limit: limitRef.current, fallback: { count: Math.max(rawCount, rawMax), max: rawMax } });
        void afterWrite?.();
      } else if (code && code.startsWith('bot_')) {
        setError(errorMessage(err) || t('bots.fromChat.failed'));
      } else {
        setError(t('bots.fromChat.failed'));
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={session !== null} onOpenChange={onOpenChange}>
      <DialogContent keepOnOutsideClick className="max-w-[460px] gap-0 p-0 [overflow-wrap:anywhere] max-md:p-0" closeLabel={t('common.close')} data-become-partner="">
        <div className="flex flex-col gap-1 px-5 pt-5">
          <DialogTitle className="text-[16px] font-bold">{t('bots.fromChat.title')}</DialogTitle>
          <DialogDescription className="text-[12px] leading-relaxed">
            {project ? t('bots.fromChat.description', { project }) : t('bots.fromChat.descriptionNoProject')}
            {showViewerNotice && (
              <span className="mt-1 block">{t('bots.fromChat.viewersNotice')}</span>
            )}
          </DialogDescription>
        </div>
        <div className="flex flex-col gap-4 px-5 py-4">
          {placesTaken && (
            <p role="status" className="flex items-start gap-2 rounded-lg border border-edge bg-foreground/[0.03] px-3 py-2 text-[12px] leading-relaxed text-muted shadow-elevation-0">
              <Info className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span className="min-w-0 flex-1">
                {t('bots.fromChat.full', { max: placesTaken.max, main: mainName })}
                <span className="ml-1.5 whitespace-nowrap font-mono">{t('bots.fromChat.places', { taken: placesTaken.count, max: placesTaken.max })}</span>
              </span>
            </p>
          )}
          <div className="flex items-start gap-4">
            {/* The face it will have: the name's own, until he picks another. */}
            <BotAvatar avatar={null} name={name.trim()} size={64} className="shrink-0" />
            <label className="flex min-w-0 flex-1 flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-foreground">{t('bots.fromChat.name')}</span>
              <Input
                value={name}
                autoFocus
                maxLength={64}
                onChange={(event) => setName(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && !event.nativeEvent.isComposing) void submit();
                }}
                placeholder={t('bots.fromChat.namePlaceholder')}
                className="text-[13px]"
              />
            </label>
          </div>
          {error && (
            <p role="alert" className="rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
              {error}
            </p>
          )}
        </div>
        <div className="flex items-center gap-2 border-t border-border px-5 py-3">
          <p className="min-w-0 flex-1 text-[11px] leading-relaxed text-muted">{blocked ? null : t('bots.fromChat.later')}</p>
          <Button type="button" variant="outline" size="sm" onClick={() => onOpenChange(false)}>
            {t('common.cancel')}
          </Button>
          <Button type="button" size="sm" onClick={() => void submit()} disabled={submitting || blocked}>
            {submitting ? <Loader2 className="size-3.5 animate-spin" /> : <Check className="size-3.5" />}
            {t('bots.fromChat.confirm')}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
};
