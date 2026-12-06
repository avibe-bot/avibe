import { CheckCircle, Download, RotateCcw, X, XCircle } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

export type DownloadToastState =
  | { kind: 'known'; downloaded: string; total: string; percent: number }
  | { kind: 'unknown'; downloaded: string }
  | { kind: 'saved' }
  | { kind: 'failed'; reason: string };

const copy = {
  known: '正在下载',
  unknown: '正在下载',
  saved: '下载完成',
  failed: '下载失败',
};

export function DownloadProgressToast({
  filename,
  state,
}: {
  filename: string;
  state: DownloadToastState;
}) {
  const failed = state.kind === 'failed';
  const saved = state.kind === 'saved';
  const Icon = failed ? XCircle : saved ? CheckCircle : Download;

  return (
    <div
      role="status"
      aria-live="polite"
      aria-atomic="true"
      className={cn(
        'pointer-events-auto w-full rounded-lg border border-edge bg-popover px-4 py-3 shadow-elevation-2',
        failed
          ? 'bg-linear-to-r from-destructive/10 to-destructive/10'
          : 'bg-linear-to-r from-mint/10 to-mint/10',
      )}
    >
      <div className="flex items-start gap-3">
        <Icon
          aria-hidden="true"
          className={cn('mt-0.5 size-5 shrink-0', failed ? 'text-destructive-ink' : 'text-mint-ink')}
        />
        <div className="min-w-0 flex-1">
          <div className={cn('text-sm font-semibold', failed ? 'text-destructive-ink' : 'text-foreground')}>
            {copy[state.kind]}
          </div>
          <div className="mt-0.5 line-clamp-2 break-all text-xs font-medium text-foreground">{filename}</div>

          {state.kind === 'known' && (
            <>
              <div className="mt-2 flex items-center justify-between gap-3 text-xs text-muted">
                <span className="tabular-nums">{state.downloaded} / {state.total}</span>
                <span className="shrink-0 font-semibold tabular-nums text-mint-ink">{state.percent}%</span>
              </div>
              <div
                className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-mint/15"
                role="progressbar"
                aria-label="下载进度"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={state.percent}
              >
                <div
                  className="h-full origin-left rounded-full bg-mint"
                  style={{ transform: `scaleX(${state.percent / 100})` }}
                />
              </div>
            </>
          )}

          {state.kind === 'unknown' && (
            <div className="mt-2 text-xs text-muted">
              <span className="tabular-nums">{state.downloaded}</span> 已下载 · 总大小未知
            </div>
          )}

          {state.kind === 'saved' && (
            <div className="mt-1.5 text-xs text-muted">已保存到“下载”</div>
          )}

          {state.kind === 'failed' && (
            <div className="mt-1.5 text-xs text-destructive-ink">{state.reason}</div>
          )}
        </div>

        <Button
          variant="ghost"
          size="icon"
          className="size-11 shrink-0 text-muted md:size-8"
          aria-label="关闭"
        >
          <X className="size-4" />
        </Button>
      </div>

      {failed && (
        <div className="-mx-4 -mb-3 mt-3 px-3 py-2 md:mx-0 md:mb-0 md:mt-2 md:flex md:justify-end md:p-0">
          <Button
            variant="ghost"
            size="sm"
            className="h-11 w-full justify-center gap-1.5 text-destructive-ink md:h-8 md:w-auto"
          >
            <RotateCcw className="size-3.5" />
            重试
          </Button>
        </div>
      )}
    </div>
  );
}
