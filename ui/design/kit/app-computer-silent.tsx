// Proposed: the App when the computer does not answer. Native iOS chrome the web cannot render, drawn
// from the SwiftUI views in ios/Avibe/RootView.swift: the card over a kept page and the screen with
// nothing kept are shipped (their words are the App's own); the button that opens the scanner and the
// scanner are new. Static: no handlers, no effects, tokens from ui/src/index.css only.
import { CameraOff, WifiOff, X } from 'lucide-react';
import { cn } from '@/lib/utils';
import { useDraft } from './draft';

/** The App's card over a kept page (`RuntimeCachedPageTimeoutBanner`): shipped; one line each, as the
 *  App cuts them. It stands clear of the field by default; `asBuilt` puts it where the App's fixed
 *  distance from the bottom edge puts it today. */
export function KeptPageCard({ instance, asBuilt = false }: { instance: string; asBuilt?: boolean }) {
  const t = useDraft();
  return (
    <div
      className={cn(
        'pointer-events-none fixed inset-x-4 z-[60]',
        asBuilt ? 'bottom-[calc(env(safe-area-inset-bottom)+4.5rem)]' : 'bottom-[calc(env(safe-area-inset-bottom)+6.375rem)]',
      )}
    >
      <div
        role="status"
        data-kept-page-card=""
        className="flex items-center gap-2.5 rounded-2xl border border-edge bg-surface/80 px-3.5 py-3 text-foreground shadow-elevation-2 backdrop-blur-xl"
      >
        <div className="min-w-0 flex-1">
          <p className="truncate text-[15px] font-semibold leading-5">{t(`暂时连不上 ${instance}`, `Can't reach ${instance} right now`)}</p>
          <p className="mt-0.5 truncate text-xs leading-4 text-muted">{t('显示的是上次的内容', 'Showing what was here last')}</p>
        </div>
        <span className="shrink-0 rounded-full bg-primary/15 px-3 py-1 text-[15px] leading-5 text-primary-ink">{t('重试', 'Retry')}</span>
        <X aria-hidden className="size-4 shrink-0 text-muted" />
      </div>
    </div>
  );
}

/** The App's screen when nothing is kept (`ListenerRecoveryFailure`, the system's empty-state view),
 *  with the one new button. `detail` keeps the shipped line under the title. */
export function NothingKeptScreen({ instance, detail = true }: { instance: string; detail?: boolean }) {
  const t = useDraft();
  return (
    <div className="flex h-full flex-col items-center justify-center bg-background px-6 pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)] text-center text-foreground">
      <WifiOff aria-hidden className="size-12 text-muted" />
      {/* The name stays whole when the title takes two lines. */}
      <h1 className="mt-4 text-[22px] font-bold leading-7">{t('暂时连不上', "Can't reach")} <span className="inline-block">{instance}</span></h1>
      {detail && <p className="mt-2 text-[15px] leading-5 text-muted">{t('请检查网络连接后重试。', 'Check the connection and try again.')}</p>}
      <div className="mt-6 flex flex-col items-center gap-3 text-[15px] leading-5">
        <span className="rounded-full bg-primary px-4 py-2 font-medium text-primary-foreground">{t('重试', 'Try Again')}</span>
        <span data-scan-entry="" className="rounded-full bg-primary/15 px-4 py-2 text-primary-ink">{t('扫描电脑上的二维码', 'Scan the code on your computer')}</span>
        <span className="px-4 py-2 text-primary-ink">{t('其他实例', 'Other Instances')}</span>
      </div>
    </div>
  );
}

export type ScanState = 'scanning' | 'wrong' | 'expired' | 'noCamera';

/** The App's scanner: the camera, one line, and the way out. What a scan could not take stands in
 *  the line's place while the camera goes on looking. The dark ground stands for the camera's picture. */
export function CodeScanner({ instance, state = 'scanning' }: { instance: string; state?: ScanState }) {
  const t = useDraft();
  // Each part stays whole when the line breaks.
  const line = {
    scanning: [t('在电脑上打开', 'On your computer, open'), t('设置 › 设备 › 添加设备', 'Settings › Devices › Add a device')],
    wrong: [t(`这不是 ${instance} 的二维码`, `This code isn't ${instance}'s`)],
    expired: [t('这个码已失效，', 'This code has expired.'), t('请在电脑上重新打开「添加设备」', 'Reopen “Add a device” on your computer')],
    noCamera: [],
  }[state];
  return (
    <div className="relative flex h-full flex-col bg-island pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)] text-island-foreground">
      <div className="flex h-11 shrink-0 items-center px-4 text-[17px] leading-6">{t('取消', 'Cancel')}</div>
      {state === 'noCamera' ? (
        <div className="flex flex-1 flex-col items-center justify-center px-10 pb-11 text-center">
          <CameraOff aria-hidden className="size-12 text-island-foreground/60" />
          <p className="mt-4 text-[22px] font-bold leading-7">{t('Avibe 无法使用相机', 'Avibe can’t use the camera')}</p>
          <span className="mt-6 rounded-full bg-island-foreground px-4 py-2 text-[15px] font-medium leading-5 text-island">{t('打开设置', 'Open Settings')}</span>
        </div>
      ) : (
        <div className="flex flex-1 flex-col items-center justify-center px-10 pb-11 text-center">
          <div className="grid size-60 place-items-center rounded-3xl border-2 border-island-foreground/80 bg-island-foreground/5 text-xs text-island-foreground/40">
            {t('相机画面', 'Camera')}
          </div>
          <p data-scan-line="" className={cn('mt-6 flex min-h-12 items-start justify-center text-[15px] leading-6', state !== 'scanning' && 'font-semibold')}>
            <span>{line.map((part) => <span key={part} className="mx-0.5 inline-block">{part}</span>)}</span>
          </p>
        </div>
      )}
    </div>
  );
}
