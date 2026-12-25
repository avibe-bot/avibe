// macOS Desktop illustrations for remote access paused recovery (ui/design:
// remote-access/avault-recovery/desktop-*). macOS draws the menu bar menu and
// the notification natively; these illustrations render the shipped i18n strings
// from `ui/src/i18n/{en,zh}.json` in their exact order.
import { createContext, useContext, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Check } from 'lucide-react';

import logo from '@/assets/logo.png';
import { Badge } from '@/components/ui/badge';

import { MacNotification } from './desktop-notification-actions';

export type DraftLang = 'zh' | 'en';

const Forced = createContext<DraftLang | null>(null);

/** Forces illustration-only notes into one language for `-en` frames. */
export function DraftLanguage({ lang, children }: { lang: DraftLang; children: ReactNode }) {
  return <Forced.Provider value={lang}>{children}</Forced.Provider>;
}

function useCopy(): (zh: string, en: string) => string {
  const forced = useContext(Forced);
  const { i18n } = useTranslation();
  const english = forced ? forced === 'en' : i18n.language.startsWith('en');
  return (zh, en) => (english ? en : zh);
}

function MacMenuBarScene({ note, menu, children }: { note: string; menu?: ReactNode; children?: ReactNode }) {
  const d = useCopy();
  return (
    <div className="flex h-full flex-col bg-background text-foreground">
      <div className="relative z-10 flex h-7 shrink-0 items-center justify-end gap-3 border-b border-edge bg-surface px-4 text-xs text-muted">
        <span className={`relative flex h-5 items-center rounded px-1.5 ${menu ? 'bg-wash-press' : ''}`}>
          <img src={logo} alt="" className="size-4 rounded-sm" />
          {menu && <div className="absolute right-0 top-full mt-1.5">{menu}</div>}
        </span>
        <span>{d('11月20日 周五 10:24', 'Fri Nov 20 10:24')}</span>
      </div>
      <div className="relative flex-1 bg-surface-2">
        <div className="absolute left-5 top-4 flex max-w-sm flex-col gap-1.5">
          <Badge variant="secondary" className="self-start">{d('示意 · 由 macOS 绘制', 'Illustration · macOS draws this')}</Badge>
          <p className="text-xs leading-relaxed text-muted">{note}</p>
        </div>
        {children}
      </div>
    </div>
  );
}

type MenuLine =
  | { kind: 'separator' }
  | { kind: 'item'; label: string; disabled?: boolean; checked?: boolean; shortcut?: string; chosen?: boolean };

function MacMenu({ lines }: { lines: MenuLine[] }) {
  return (
    <div className="w-80 rounded-lg border border-edge bg-popover p-1 text-[13px] text-popover-foreground shadow-elevation-3">
      {lines.map((line, index) => (line.kind === 'separator' ? (
        <div key={`separator-${index}`} className="mx-2 my-1 h-px bg-border" />
      ) : (
        <div
          key={line.label}
          className={`flex items-center gap-1.5 rounded-md px-2 py-1 ${line.chosen ? 'bg-primary text-primary-foreground' : line.disabled ? 'text-muted' : 'text-foreground'}`}
        >
          <span className="flex w-3.5 shrink-0 justify-center">{line.checked && <Check className="size-3.5" />}</span>
          <span className="min-w-0 flex-1 truncate">{line.label}</span>
          {line.shortcut && <span className={line.chosen ? undefined : 'text-muted'}>{line.shortcut}</span>}
        </div>
      )))}
    </div>
  );
}

/** Avibe's menu-bar menu with the two shipped remote-access paused lines under the Runtime's. */
export function PausedTrayMenu() {
  const { t } = useTranslation();
  const d = useCopy();
  const lines: MenuLine[] = [
    { kind: 'item', label: t('desktopBootstrap.tray.open') },
    { kind: 'item', label: t('desktopBootstrap.tray.serving', { address: '127.0.0.1:5123' }), disabled: true },
    { kind: 'item', label: t('desktopBootstrap.tray.remoteAccessPaused'), disabled: true },
    { kind: 'item', label: t('desktopBootstrap.tray.remoteAccessUnlock'), chosen: true },
    { kind: 'separator' },
    { kind: 'item', label: t('desktopBootstrap.computerUse.ready'), checked: true },
    { kind: 'item', label: t('desktopBootstrap.tray.settings'), shortcut: '⌘,' },
    { kind: 'item', label: t('desktopBootstrap.updater.menu') },
    { kind: 'item', label: t('desktopBootstrap.updater.testChannel') },
    { kind: 'item', label: t('desktopBootstrap.tray.login'), checked: true },
    { kind: 'item', label: t('desktopBootstrap.notifications.toggle'), checked: true },
    { kind: 'item', label: t('desktopBootstrap.pet.toggle') },
    { kind: 'item', label: t('desktopBootstrap.pet.shortcutSettings') },
    { kind: 'separator' },
    { kind: 'item', label: t('desktopBootstrap.tray.quit'), shortcut: '⌘Q' },
  ];
  return (
    <MacMenuBarScene
      menu={<MacMenu lines={lines} />}
      note={d(
        '远程访问在等钥匙串时，菜单里多两行，紧跟在运行时那一行下面：一行状态，一行操作。点操作就直接弹出 macOS 的解锁对话框，不用先开窗口；没解成，再把窗口带到「设置 · 设备」，那里说原因。恢复后两行都消失，图标不变。',
        "While remote access waits on the Keychain, the menu gains two lines right under the Runtime's: one for the state, one for the action. The action opens the macOS unlock dialog directly, with no window first; if it does not go through, the window comes forward on Settings · Devices, which says why. Both lines go away once it is back; the icon does not change.",
      )}
    />
  );
}

/** The one notification of an incident, using the shipped catalog copy. */
export function PausedNotification() {
  const { t } = useTranslation();
  const d = useCopy();
  return (
    <MacMenuBarScene
      note={d(
        '每次暂停只发一条：第一次发现远程访问在等钥匙串、并且 Avibe 的窗口不在前台时发出；之后不再重复，恢复后这一条自己撤掉。点按它会把窗口带到「设置 · 设备」，并直接弹出 macOS 的解锁对话框。成功不另发通知。',
        "One per incident: sent the first time remote access is found waiting on the Keychain while Avibe's window is not in front, never repeated, and withdrawn once it is back. Clicking it brings the window forward on Settings · Devices and opens the macOS unlock dialog right away. Success sends nothing.",
      )}
    >
      <div className="absolute right-4 top-4">
        <MacNotification
          title={t('desktopBootstrap.notifications.remoteAccessPaused.title')}
          body={t('desktopBootstrap.notifications.remoteAccessPaused.body')}
          time={d('刚刚', 'now')}
        />
      </div>
    </MacMenuBarScene>
  );
}
