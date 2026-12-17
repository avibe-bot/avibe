import { TriangleAlert } from 'lucide-react';
import { Button } from '@/components/ui/button';

type Props = {
  explanation: string;
  confirmLabel: string;
  declineLabel: string;
  busy?: boolean;
  onConfirm?: () => void;
  onDecline?: () => void;
};

// ui/design: browser-extension/popup/key-change-confirm
export function BrowserKeyConfirmationActions({ explanation, confirmLabel, declineLabel, busy, onConfirm, onDecline }: Props) {
  return <div className="flex flex-col gap-2.5 px-3 pb-3">
    <div role="status" className="flex gap-2.5 rounded-lg border border-gold/40 bg-gold-soft px-3 py-2.5 text-xs leading-5">
      <TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-gold-ink" /><span>{explanation}</span>
    </div>
    <div className="flex gap-2">
      <Button size="sm" variant="brand" disabled={busy} onClick={onConfirm}>{confirmLabel}</Button>
      <Button size="sm" variant="ghost" disabled={busy} onClick={onDecline}>{declineLabel}</Button>
    </div>
  </div>;
}
