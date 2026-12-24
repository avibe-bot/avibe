// The switch that turns letters between Bots on, and what it says when this Avibe itself cannot exchange
// letters with other Avibes (proposal). The switch has no place in the interface yet; it is drawn as one more row of
// Settings › Experimental, in the shape of the rows there. When mail is on and something stands in the way,
// one quiet line stands under the row with the one thing to do about it: no notice, nothing in a chat, and
// gone when it is solved. At most one line, the first cause that applies. Letters between this Avibe's own
// Bots are not affected by any of them. While the setting itself cannot be read, the row draws no switch
// (it would claim "off"), and the page says so under the list, where it says that a switch could not be saved.
import type { ReactNode } from 'react';
import { Mail } from 'lucide-react';

import { ToggleSwitch } from '@/components/settings/SettingsPrimitives';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';

/** What stands in the way: one sentence and, where he can do something, one button. */
export interface MailBlock {
  line: string;
  action?: string;
}

/** Asked before a new key is made: the one answer here that destroys something. */
export interface MailNewKeyConfirm {
  title: string;
  description: string;
  confirm: string;
  cancel: string;
}

const noop = () => {};

/** A failure of this row (a new key could not be made, the setting could not be read), under the list. */
export function MailRowAlert({ children }: { children: string }): ReactNode {
  return (
    <p role="alert" className="text-xs text-destructive">
      {children}
    </p>
  );
}

export function MailExperimentRow({
  title,
  description,
  enabled,
  block,
  confirm,
}: {
  title: string;
  description: string;
  /** Absent while the setting cannot be read: then no switch is drawn. */
  enabled?: boolean;
  block?: MailBlock;
  /** Drawn open over the page, as it stands after the button was pressed. */
  confirm?: MailNewKeyConfirm;
}): ReactNode {
  return (
    <div data-experiment="mail" className="flex flex-col gap-2.5 border-t border-border px-4 py-3.5 md:px-5">
      <div className="flex min-h-9 items-center gap-3">
        <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
          <Mail className="size-4 text-mint-ink" />
        </span>
        <span className="flex min-w-0 flex-1 flex-col gap-1">
          <span className="text-sm font-semibold text-foreground">{title}</span>
          <span className="text-xs leading-relaxed text-muted">{description}</span>
        </span>
        {enabled === undefined ? null : <ToggleSwitch enabled={enabled} onClick={noop} label={title} />}
      </div>
      {enabled && block ? (
        <div data-mail-block="" className="flex flex-col gap-2 pl-12 md:flex-row md:items-center md:gap-4">
          <span className="min-w-0 flex-1 text-xs leading-relaxed text-foreground">{block.line}</span>
          {block.action ? (
            <Button variant="secondary" size="xs" className="shrink-0 self-start md:self-center">
              {block.action}
            </Button>
          ) : null}
        </div>
      ) : null}
      {confirm ? (
        <ConfirmDialog
          open
          onOpenChange={noop}
          onConfirm={noop}
          destructive
          title={confirm.title}
          description={confirm.description}
          confirmLabel={confirm.confirm}
          cancelLabel={confirm.cancel}
        />
      ) : null}
    </div>
  );
}
