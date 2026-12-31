import { useTranslation } from 'react-i18next';
import { isVersion, normalizeVersion } from './update/versions';

/** Display-only metadata from the catalog, also guarded for older or malformed bridges. */
export function InstanceVersion({ version }: { version?: string | null }) {
  const { t } = useTranslation();
  if (typeof version !== 'string') return null;
  const value = version.trim();
  if (!value || value.length > 80 || /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u.test(value)) return null;
  // The Runtime also reports `dev` for source checkouts and a clipped value for very long versions.
  // Keep that display evidence without making it look like an exact release number.
  const shown = isVersion(value) ? `${t('dashboard.versionPrefix')}${normalizeVersion(value)}` : value;
  return <span data-instance-version className="max-w-full rounded-md bg-field px-1.5 py-0.5 text-xs font-normal leading-4 tabular-nums text-muted [overflow-wrap:anywhere]">{shown}</span>;
}
