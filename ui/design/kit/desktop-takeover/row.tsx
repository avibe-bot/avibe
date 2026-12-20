// The Settings row (ui/design: desktop/takeover/settings-*): one preference panel in Settings › General,
// beside the remote-update row, present only inside Avibe Desktop on this computer, for its owner.
import { Check } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { SettingsPanel } from '@/components/settings/SettingsPrimitives';
import { Button } from '@/components/ui/button';

import { takeoverCopy } from './copy';

/** offer: connected to a command-line Avibe, the switch is possible. refused: connected, and the
 *  engine already knows it would refuse. managed: Avibe Desktop manages Avibe; nothing to press. */
export type TakeoverRowState = 'offer' | 'refused' | 'managed';

export function TakeoverSettingRow({ state }: { state: TakeoverRowState }) {
  const { i18n } = useTranslation();
  const copy = takeoverCopy(i18n.language);
  if (state === 'managed') {
    return (
      <SettingsPanel
        variant="preference"
        title={copy.row.title}
        description={copy.offered.managedDescription}
        actions={
          <span role="status" className="inline-flex items-center gap-1.5 text-sm font-medium text-mint-ink">
            <Check className="size-4" />
            {copy.offered.managed}
          </span>
        }
      />
    );
  }
  return (
    <SettingsPanel
      variant="preference"
      title={copy.row.title}
      description={
        <>
          {copy.row.description}
          {state === 'refused' && <span role="status" className="mt-1 block text-foreground">{copy.row.updateFirst}</span>}
        </>
      }
      actions={<Button variant="outline" disabled={state === 'refused'}>{copy.row.action}</Button>}
    />
  );
}
