// Proposed: the App when the computer does not answer. Native iOS chrome the web cannot render, drawn
// from the SwiftUI views in ios/Avibe/RootView.swift. The card over a kept page and the screen with
// nothing kept are shipped (their words are the App's own). New: where the way on is the code on the
// computer, the scan stands in Retry's place, and the scanner; and the question before the App forgets
// a computer. Static: no effects, tokens from ui/src/index.css only.
import { CameraOff, WifiOff, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { cn } from '@/lib/utils';
import { useDraft } from './draft';

const noop = () => {};

/** The App's card over a kept page (`RuntimeCachedPageTimeoutBanner`): one line each, as the App cuts
 *  them, clear of the field. `scan`: the way on is the code on the computer. */
export function KeptPageCard({ instance, scan = false }: { instance: string; scan?: boolean }) {
  const t = useDraft();
  return (
    <div className="pointer-events-none fixed inset-x-4 bottom-[calc(env(safe-area-inset-bottom)+6.375rem)] z-[60]">
      <div
        role="status"
        data-kept-page-card=""
        className="flex items-center gap-2.5 rounded-2xl border border-edge bg-surface/80 px-3.5 py-3 text-foreground shadow-elevation-2 backdrop-blur-xl"
      >
        <div className="min-w-0 flex-1">
          <p className="truncate text-[15px] font-semibold leading-5">{t(`暂时连不上 ${instance}`, `Can't reach ${instance}`)}</p>
          <p className="mt-0.5 truncate text-xs leading-4 text-muted">{t('显示的是上次的内容', 'Showing what was here last')}</p>
        </div>
        <span className="shrink-0 rounded-full bg-primary/15 px-3 py-1 text-[15px] leading-5 text-primary-ink">
          {scan ? t('扫码', 'Scan') : t('重试', 'Retry')}
        </span>
        <X aria-hidden className="size-4 shrink-0 text-muted" />
      </div>
    </div>
  );
}

/** The App's screen when nothing is kept (`ListenerRecoveryFailure`, the system's empty-state view).
 *  `scan`: the way on is the code on the computer. */
export function NothingKeptScreen({ instance, scan = false }: { instance: string; scan?: boolean }) {
  const t = useDraft();
  return (
    <div className="flex h-full flex-col items-center justify-center bg-background px-6 pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)] text-center text-foreground">
      <WifiOff aria-hidden className="size-12 text-muted" />
      {/* The name stays whole when the title takes two lines. */}
      <h1 className="mt-4 text-[22px] font-bold leading-7">{t('暂时连不上', "Can't reach")} <span className="inline-block">{instance}</span></h1>
      <div className="mt-6 flex flex-col items-center gap-3 text-[15px] leading-5">
        <span data-way-on="" className="rounded-full bg-primary px-4 py-2 font-medium text-primary-foreground">
          {scan ? t('扫描电脑上的二维码', 'Scan the code on your computer') : t('重试', 'Try Again')}
        </span>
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
  // Each part stays whole when the line breaks; after a Chinese comma no space follows.
  const line = {
    scanning: [t('在电脑上打开 ', 'On your computer, open '), t('设置 › 设备 › 添加设备', 'Settings › Devices › Add a device')],
    wrong: [t(`这不是 ${instance} 的二维码。`, `This code isn't ${instance}'s.`)],
    expired: [t('二维码已过期，', 'This code has expired. '), t('请扫电脑上现在这个。', 'Scan the one on your computer now.')],
    noCamera: [t('要扫码，', 'To scan, '), t('请允许 Avibe 使用相机。', 'allow Avibe to use the camera.')],
  }[state];
  const parts = line.map((part) => <span key={part} className="inline-block whitespace-pre">{part}</span>);
  return (
    <div className="relative flex h-full flex-col bg-island pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)] text-island-foreground">
      <div className="flex h-11 shrink-0 items-center px-4 text-[17px] leading-6">{t('取消', 'Cancel')}</div>
      {state === 'noCamera' ? (
        <div className="flex flex-1 flex-col items-center justify-center px-10 pb-11 text-center">
          <CameraOff aria-hidden className="size-12 text-island-foreground/60" />
          <p className="mt-4 text-[17px] font-semibold leading-6">{parts}</p>
          <span className="mt-6 rounded-full bg-island-foreground px-4 py-2 text-[15px] font-medium leading-5 text-island">{t('打开设置', 'Open Settings')}</span>
        </div>
      ) : (
        <div className="flex flex-1 flex-col items-center justify-center px-10 pb-11 text-center">
          <div className="grid size-60 place-items-center rounded-3xl border-2 border-island-foreground/80 bg-island-foreground/5 text-xs text-island-foreground/40">
            {t('相机画面', 'Camera')}
          </div>
          <p data-scan-line="" className={cn('mt-6 flex min-h-12 items-start justify-center text-[15px] leading-6', state !== 'scanning' && 'font-semibold')}>
            <span>{parts}</span>
          </p>
        </div>
      )}
    </div>
  );
}

/** The question before the App forgets a computer, asked by a long press on its row in the App's
 *  list: the shipped ConfirmDialog with draft words. */
export function ForgetComputerQuestion({ instance }: { instance: string }) {
  const t = useDraft();
  const { language } = useTranslation().i18n;
  return (
    <ConfirmDialog
      open
      onOpenChange={noop}
      destructive
      title={t('忘记这台电脑？', 'Forget this computer?')}
      description={language.startsWith('en')
        ? `To open ${instance} again, this phone will need to scan the code on that computer, or wait to be confirmed as a new device.`
        // Each phrase stays whole when the sentence breaks.
        : [`之后要再打开「${instance}」，`, '这台手机需要', '重新扫描电脑上的二维码，', '或作为新设备等待确认。'].map((phrase) => (
          <span key={phrase} className="inline-block">{phrase}</span>
        ))}
      confirmLabel={t('忘记', 'Forget')}
      onConfirm={noop}
    />
  );
}
