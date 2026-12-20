// What the reader's words answer: one small removable piece above the composer's box, where staged files sit
// and drawn as they are (the shipped chip). It is there only when the conversation was opened from a row of
// 找你. Sending binds the reply to that message, so its row moves to 你回过; removing the piece makes the
// message an ordinary one. Nothing is guessed: no sign, no binding. Props only.
import { X } from 'lucide-react';

import { Button } from '@/components/ui/button';

import { type Lang, t } from './copy';

/** Why Send is unavailable while the sign is armed and a file is staged: a bound reply carries no files. It
 *  ends the chip row; either × beside it (on the file, on the sign) takes it away. */
export function ReplyNoFiles({ lang = 'zh' }: { lang?: Lang }) {
  return <span className="self-center text-xs text-muted">{t(lang, 'live.reply.noFiles')}</span>;
}

export function ReplySign({ subject, lang = 'zh' }: { subject: string; lang?: Lang }) {
  return (
    <div className="flex min-w-0 max-w-full items-center gap-2 rounded-lg border border-edge bg-surface-2 py-1 pl-2.5 pr-1 text-xs shadow-elevation-0">
      <span className="shrink-0 text-muted">{t(lang, 'live.reply.to')}</span>
      <span className="min-w-0 truncate font-medium text-foreground">{subject}</span>
      <Button type="button" variant="ghost" size="icon" aria-label={t(lang, 'live.reply.remove')} className="size-5 shrink-0 text-muted hover:text-foreground">
        <X className="size-3.5" />
      </Button>
    </div>
  );
}
