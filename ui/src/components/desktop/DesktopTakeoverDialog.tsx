// The CLI-to-Desktop Runtime take-over dialog (ui/design: desktop/takeover/ask,
// desktop/takeover/ask-checking, desktop/takeover/ask-refused, desktop/takeover/failed-restored).
// Built from the Workbench's shipped Dialog primitive (max-w-lg): the ask and
// checking states have two named exits and no close mark; refusals and restored
// failures show one sentence and a single Close button.
import { useLayoutEffect, useRef } from 'react';
import { LoaderCircle } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '../ui/dialog';

export type DesktopTakeoverDialogMode =
  | { kind: 'ask' }
  | { kind: 'checking' }
  | { kind: 'refused'; message: string }
  | { kind: 'failed'; message: string };

const noop = () => {};

/** Keep the Settings path name on a single line ("「设置 › 常规」", "Settings › General"). */
function Sentence({ children }: { children: string }) {
  return (
    <>
      {children.split(/(「[^」]*」|Settings › General)/).map((part, index) => (
        index % 2 === 1 ? <span key={index} className="whitespace-nowrap">{part}</span> : part
      ))}
    </>
  );
}

export function DesktopTakeoverDialog({
  open,
  mode,
  onAccept,
  onDecline,
  onClose,
}: {
  open: boolean;
  mode: DesktopTakeoverDialogMode;
  onAccept: () => void;
  onDecline: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const closeLabel = t('desktopTakeover.dialog.close');
  const contentRef = useRef<HTMLDivElement | null>(null);
  const checking = mode.kind === 'checking';

  // Move focus to the dialog container before/as the disabled accept button
  // drops focus so keyboard focus stays inside the dialog during checking.
  useLayoutEffect(() => {
    if (checking) {
      contentRef.current?.focus();
    }
  }, [checking]);

  if (mode.kind === 'refused' || mode.kind === 'failed') {
    return (
      <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }}>
        <DialogContent className="max-w-lg" closeLabel={closeLabel}>
          <DialogTitle className="sr-only">{t('desktopTakeover.dialog.title')}</DialogTitle>
          <p className="pr-6 text-sm leading-6 text-foreground">
            <Sentence>{mode.message}</Sentence>
          </p>
          <DialogFooter>
            <Button variant="brand" onClick={onClose}>{closeLabel}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    );
  }

  return (
    <Dialog open={open} onOpenChange={noop}>
      {/* Two named ways out: no close mark, and Escape or outside click does nothing.
          tabIndex=-1 keeps focus inside the dialog when both buttons disable during checking,
          and the persistent role=status node announces the transition reliably to screen readers. */}
      <DialogContent
        ref={contentRef}
        className="max-w-lg [&>button:last-child]:hidden"
        closeLabel={closeLabel}
        keepOnOutsideClick
        aria-busy={checking || undefined}
        tabIndex={-1}
        onEscapeKeyDown={(event) => event.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle>{t('desktopTakeover.dialog.title')}</DialogTitle>
        </DialogHeader>
        <div className="flex flex-col gap-3 text-sm leading-6 text-foreground">
          <p><Sentence>{t('desktopTakeover.dialog.bodyFirst')}</Sentence></p>
          <p><Sentence>{t('desktopTakeover.dialog.bodySecond')}</Sentence></p>
        </div>
        <p className="text-xs leading-5 text-muted">{t('desktopTakeover.dialog.declineNote')}</p>
        <DialogFooter>
          <Button variant="ghost" disabled={checking} onClick={onDecline}>
            {t('desktopTakeover.dialog.decline')}
          </Button>
          <Button
            variant="brand"
            disabled={checking}
            onClick={() => {
              contentRef.current?.focus();
              onAccept();
            }}
          >
            {checking && <LoaderCircle className="size-4 motion-safe:animate-spin" />}
            {t('desktopTakeover.dialog.accept')}
          </Button>
          <span role="status" className="sr-only">
            {checking ? t('desktopTakeover.dialog.checking') : ''}
          </span>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
