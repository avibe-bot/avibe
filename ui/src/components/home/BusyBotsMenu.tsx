import type { ReactNode } from 'react';
import { useNavigate } from 'react-router-dom';

import { ResponsiveMenu } from '@/components/ui/responsive-menu';
import { BotSwitchRow } from '@/components/workbench/bots/BotSwitchRow';
import { useWorkbenchInbox } from '@/context/WorkbenchInboxContext';
import { botSessionPath, type Bot } from '@/lib/bots';

/** Mounted only while the list is open, so only then does it follow the Inbox feed for the previews. */
function BusyList({ running, onPick }: { running: Bot[]; onPick: (bot: Bot) => void }) {
  useWorkbenchInbox();
  return (
    <ul className="flex flex-col gap-1 p-1">
      {running.map((bot) => (
        <li key={bot.handle}>
          <BotSwitchRow bot={bot} onPick={() => onPick(bot)} />
        </li>
      ))}
    </ul>
  );
}

export function BusyBotsMenu({
  running,
  label,
  open,
  onOpenChange,
  trigger,
}: {
  running: Bot[];
  label: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  trigger: ReactNode;
}) {
  const navigate = useNavigate();
  return (
    <ResponsiveMenu
      open={open}
      onOpenChange={onOpenChange}
      trigger={trigger}
      sheetTitle={label}
      align="center"
      className="w-80"
    >
      {open && <BusyList running={running} onPick={(bot) => { onOpenChange(false); navigate(botSessionPath(bot)); }} />}
    </ResponsiveMenu>
  );
}
