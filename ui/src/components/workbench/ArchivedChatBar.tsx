import { Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';

export interface ArchivedChatBarProps {
  /** A topic with a partner, which is ended rather than archived. */
  topic?: boolean;
  /** What the bar says in place of "archived": a topic that cannot be written in for another reason
   *  (its partner is gone) stands in the same bar. */
  label?: string;
  /** Whether this archived chat can offer the Bring back button (false for
   *  chat-app chats, partners' main chats, background/system rows, viewers
   *  without edit rights, or after a terminal server refusal). */
  canRestore: boolean;
  restoring?: boolean;
  /** True while archive teardown is still settling (``409 archive_unfinished``):
   *  the Bring back button stays disabled for that moment without auto-retrying. */
  archiveUnfinished?: boolean;
  /** True when the chat's owning Project is also archived (``409 project_archived``
   *  or row hint). The button stays beside the sentence so the user can retry
   *  right after reopening the Project. */
  projectArchived?: boolean;
  projectName?: string | null;
  /** Server answered ``forbidden``, ``not_chat``, or ``reserved_session`` to a press. */
  refused?: boolean;
  /** Server answered ``404 not_found`` to a press. */
  notFound?: boolean;
  error?: string | null;
  onRestore: () => void;
}

/**
 * Bottom bar shown in place of the composer for an archived chat
 * (ui/design: chat/archived/bar). Displays the quiet archived label alongside
 * an optional Bring back action and any refusal explanation.
 */
export function ArchivedChatBar({
  topic = false,
  label,
  canRestore,
  restoring = false,
  archiveUnfinished = false,
  projectArchived = false,
  projectName,
  refused = false,
  notFound = false,
  error = null,
  onRestore,
}: ArchivedChatBarProps) {
  const { t } = useTranslation();
  const trimmedProjectName = projectName?.trim() || null;
  const showButton = canRestore && !refused && !notFound;

  return (
    <div
      data-archived-chat-bar=""
      className="shrink-0 px-4 pb-[max(1rem,env(safe-area-inset-bottom))] pt-3 md:px-8 md:pb-4"
      style={{ background: 'linear-gradient(to top, var(--background) 65%, transparent)' }}
    >
      <div className="mx-auto flex w-full max-w-[1080px] flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3">
        <div className="flex items-center justify-between gap-3">
          <span className="text-[13px] font-medium text-muted">
            {label ?? t(topic ? 'archived.title' : 'chat.archived.label')}
          </span>
          {showButton && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={restoring || archiveUnfinished}
              onClick={onRestore}
            >
              {restoring ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
              {t('chat.archived.restore')}
            </Button>
          )}
        </div>
        {projectArchived && !refused && !notFound && (
          <p className="text-[13px] leading-relaxed text-muted">
            {trimmedProjectName
              ? t('chat.archived.projectArchived', { name: trimmedProjectName })
              : t('chat.archived.projectArchivedUnnamed')}
          </p>
        )}
        {archiveUnfinished && !refused && !notFound && (
          <p className="text-[13px] leading-relaxed text-muted">
            {t('chat.archived.archiveUnfinished')}
          </p>
        )}
        {refused && (
          <p className="text-[13px] leading-relaxed text-muted">
            {t('chat.archived.cannotRestore')}
          </p>
        )}
        {notFound && (
          <p className="text-[13px] leading-relaxed text-muted">
            {t('chat.archived.notFound')}
          </p>
        )}
        {error && !projectArchived && !archiveUnfinished && !refused && !notFound && (
          <p role="alert" className="text-[12px] leading-relaxed text-destructive-ink">
            {error}
          </p>
        )}
      </div>
    </div>
  );
}
