// Separate localized effort chips rendered strictly from an explicitly
// server-declared `family_efforts` list (never inferred from spelling or display
// name). Kept separate from `chips.tsx` because `BackendModelPickerDialog` also
// runs on the setup surface, which does not load Settings-only chip copy.
import * as React from 'react';
import { useTranslation } from 'react-i18next';

import { cn } from '@/lib/utils';

export const FamilyEffortChips: React.FC<{
  efforts?: readonly string[];
  className?: string;
}> = ({ efforts, className }) => {
  const { t } = useTranslation();
  if (!efforts || efforts.length === 0) return null;
  return (
    <span className={cn('model-hub-effort-chips', className)}>
      {efforts.map((effort) => (
        <span key={effort} className="model-hub-effort-chip">
          {t(`chat.picker.effortOptions.${effort}`, { defaultValue: effort })}
        </span>
      ))}
    </span>
  );
};
