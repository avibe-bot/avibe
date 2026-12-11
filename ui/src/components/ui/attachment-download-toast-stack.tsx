import { DownloadProgressToast, DownloadToastStack } from './download-progress-toast';
import type { Attachment, DownloadState } from '@/lib/attachmentDownload';

export type DownloadToastEntry = {
  id: string;
  key: string;
  attachment: Attachment;
  state: DownloadState;
  actionUnavailable?: boolean;
};

export function AttachmentDownloadToastStack({
  entries,
  wide,
  stackClassName,
  hitRegion,
  onCompletionAction,
  onCompletionInteraction,
  onDismiss,
  onRetry,
}: {
  entries: DownloadToastEntry[];
  wide: boolean;
  stackClassName?: string;
  hitRegion?: boolean;
  onCompletionAction: (id: string) => boolean;
  onCompletionInteraction: (id: string, paused: boolean) => void;
  onDismiss: (entry: DownloadToastEntry) => void;
  onRetry: (attachment: Attachment) => void;
}) {
  return (
    <DownloadToastStack className={stackClassName} avoidMini={!hitRegion}>
      {entries.map((entry) => (
        <DownloadProgressToast
          key={entry.id}
          filename={entry.attachment.filename}
          state={entry.state}
          hitRegion={hitRegion}
          completionActions={wide && entry.state.kind === 'saved' ? entry.state.actions : undefined}
          actionUnavailable={entry.actionUnavailable}
          onCompletionAction={onCompletionAction}
          onCompletionInteraction={onCompletionInteraction}
          onDismiss={() => onDismiss(entry)}
          onAction={entry.state.kind === 'shareReady' || entry.state.kind === 'failed'
            ? () => onRetry(entry.attachment) : undefined}
        />
      ))}
    </DownloadToastStack>
  );
}
