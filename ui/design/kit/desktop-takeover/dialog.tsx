// The take-over ask and what it can answer in place (ui/design: desktop/takeover/ask*, failed-restored).
// Built from the Workbench's own dialog, as the remote-update confirmation in Settings is: the ask is
// made from the Workbench, and everything that happens while the Workbench is down is the shell's card.
import { LoaderCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';

import { takeoverCopy } from './copy';

/** ask: the question. checking: pressed, the engine is checking, nothing is touched yet. refused: the
 *  check said no, nothing was touched. failed: the switch ran, failed, and the old service is back. */
export type TakeoverDialogState = 'ask' | 'checking' | 'refused' | 'failed';

const noop = () => {};

/** A sentence with the place it names kept on one row (「设置 › 常规」, Settings › General). */
function Sentence({ children }: { children: string }) {
  return (
    <>
      {children.split(/(「[^」]*」|Settings › General)/).map((part, index) => (index % 2 === 1 ? <span key={index} className="whitespace-nowrap">{part}</span> : part))}
    </>
  );
}

export function TakeoverDialog({ state }: { state: TakeoverDialogState }) {
  const { i18n } = useTranslation();
  const copy = takeoverCopy(i18n.language);
  const checking = state === 'checking';

  if (state === 'refused' || state === 'failed') {
    // One sentence and one way out: the sentence is its own headline.
    return (
      <Dialog open onOpenChange={noop}>
        <DialogContent className="max-w-lg" closeLabel={copy.close}>
          <DialogTitle className="sr-only">{copy.title}</DialogTitle>
          <p className="pr-6 text-sm leading-6 text-foreground"><Sentence>{state === 'failed' ? copy.failedRestored : copy.refusedDatabaseAhead}</Sentence></p>
          <DialogFooter>
            <Button variant="brand">{copy.close}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    );
  }

  return (
    <Dialog open onOpenChange={noop}>
      {/* Two ways out, each with its name: no close mark, and Escape or a click outside does nothing.
          A mark would be a third answer whose meaning the person has to guess (not now, or ask again?). */}
      <DialogContent className="max-w-lg [&>button:last-child]:hidden" closeLabel={copy.close} keepOnOutsideClick onEscapeKeyDown={(event) => event.preventDefault()}>
        <DialogHeader>
          <DialogTitle>{copy.title}</DialogTitle>
        </DialogHeader>
        <div className="flex flex-col gap-3 text-sm leading-6 text-foreground">
          <p><Sentence>{copy.body[0]}</Sentence></p>
          <p><Sentence>{copy.body[1]}</Sentence></p>
        </div>
        <p className="text-xs leading-5 text-muted">{copy.declineNote}</p>
        <DialogFooter>
          <Button variant="ghost" disabled={checking}>{copy.decline}</Button>
          {/* Pressed: the button itself turns, so nothing in the dialog moves; the line is for a screen reader. */}
          <Button variant="brand" disabled={checking}>
            {checking && <LoaderCircle className="size-4 motion-safe:animate-spin" />}
            {copy.accept}
          </Button>
          {checking && <span role="status" className="sr-only">{copy.progress.checking}</span>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
