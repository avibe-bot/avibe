import { Button } from '@/components/ui/button';
import { DownloadProgressToast } from '@/components/ui/download-progress-toast';
import { useDraft } from './draft';

/** Wide macOS proposal: keep the shipped card and fit actions beside its location line. */
export function DownloadCompletionWithActions({ filename }: { filename: string }) {
  const t = useDraft();
  return (
    <div className="relative shrink-0">
      <DownloadProgressToast filename={filename} state={{ kind: 'saved', inDownloads: true }} />
      <div className="pointer-events-auto absolute right-4 bottom-2.5 flex items-center gap-1.5">
        <Button type="button" variant="ghost" size="compact">
          {t('在 Finder 中显示', 'Show in Finder')}
        </Button>
        <Button type="button" size="compact" className="px-3">
          {t('打开', 'Open')}
        </Button>
      </div>
    </div>
  );
}
