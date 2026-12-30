import { useTranslation } from 'react-i18next';
import { normalizeVersion } from './update/versions';

/** Display-only metadata from the catalog, also guarded for older or malformed bridges. */
export function InstanceVersion({ version }: { version?: string | null }) {
  const { t } = useTranslation();
  if (typeof version !== 'string') return null;
  const value = version.trim();
  if (!value || value.length > 80 || /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u.test(value)) return null;
  const shown = `${t('dashboard.versionPrefix')}${normalizeVersion(value)}`;
  return <span data-instance-version className="max-w-full rounded-md bg-field px-1.5 py-0.5 text-xs font-normal leading-4 tabular-nums text-muted [overflow-wrap:anywhere]">{shown}</span>;
}
