import type { ReactNode } from 'react';
import { Badge } from '@/components/ui/badge';

type Props = {
  name: string;
  kindLabel: string;
  origin: string;
  icon: ReactNode;
  selection?: ReactNode;
  status?: ReactNode;
  action?: ReactNode;
};

export function BrowserInstanceRow({ name, kindLabel, origin, icon, selection, status, action }: Props) {
  return (
    <div className="group flex items-center gap-3 px-3 py-2.5">
      {selection}
      <div className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-field text-muted">{icon}</div>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <span className="truncate text-sm font-medium">{name}</span>
          <Badge variant="secondary">{kindLabel}</Badge>
        </div>
        <div className="mt-0.5 break-all font-mono text-2xs text-muted">{origin}</div>
        {status && <div className="mt-1 flex items-center gap-1.5 text-2xs text-muted">{status}</div>}
      </div>
      {action}
    </div>
  );
}
