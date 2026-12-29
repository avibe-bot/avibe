// 「从 pm@alex 发出」: from which address something goes out. With more than one the line itself is what he taps.
import { ChevronDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';

export interface SentFromProps {
  address: string;
  value: string;
  options: readonly { value: string; label: string }[];
  disabled?: boolean;
  onChoose: (value: string) => void;
}

export function SentFrom({ address, value, options, disabled = false, onChoose }: SentFromProps) {
  const { t } = useTranslation();
  const line = t('contacts.mailFriends.add.sentFrom', { address });
  if (options.length < 2) return <p className="text-xs leading-relaxed text-muted [overflow-wrap:anywhere]">{line}</p>;
  return (
    // The list of the system lies over it, unseen, so it opens as every other one does here and on a phone.
    <div className="relative inline-flex max-w-full items-center gap-1 self-start rounded-md text-xs leading-relaxed text-muted focus-within:ring-2 focus-within:ring-ring hover:text-foreground">
      <span aria-hidden="true" className="min-w-0 [overflow-wrap:anywhere]">{line}</span>
      <ChevronDown aria-hidden="true" className="size-3.5 shrink-0" />
      <select
        aria-label={t('contacts.mailFriends.add.sentFromLabel')}
        className="absolute inset-0 size-full cursor-pointer opacity-0"
        value={value}
        disabled={disabled}
        onChange={(event) => onChoose(event.target.value)}
      >
        {options.map((item) => (
          <option key={item.value} value={item.value}>{item.label}</option>
        ))}
      </select>
    </div>
  );
}
