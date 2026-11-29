// View helper for Desktop App bootstrap frames (`desktop/bootstrap.design.tsx`).
// Driven by the shipped `projectBootstrapCard` projection (`ui/src/desktop/bootstrapView.ts`) and
// the shipped `desktopBootstrap` catalogs.
import { useTranslation } from 'react-i18next';

import logoImg from '@/assets/logo.png';
import {
  projectBootstrapCard,
  type BootstrapCatalog,
  type BootstrapStatus,
} from '@/desktop/bootstrapView';
import enJson from '@/i18n/en.json';
import zhJson from '@/i18n/zh.json';

const CATALOGS: Record<'en' | 'zh', BootstrapCatalog> = {
  en: enJson.desktopBootstrap as BootstrapCatalog,
  zh: zhJson.desktopBootstrap as BootstrapCatalog,
};

export function BootstrapWindow({
  status,
  slow = false,
}: {
  status: BootstrapStatus | null;
  slow?: boolean;
}) {
  const { i18n } = useTranslation();
  const locale = i18n.language.toLowerCase().startsWith('en') ? 'en' : 'zh';
  const catalog = CATALOGS[locale];
  const view = projectBootstrapCard(status, catalog, { slow });

  return (
    <main className="grid size-full place-items-center bg-background p-8 font-sans text-sm leading-normal text-foreground">
      <section
        className="flex w-full max-w-[var(--health-landing-max-w)] flex-col items-center gap-4 rounded-lg border border-border bg-card px-8 pt-10 pb-8 text-center shadow-elevation-2"
        aria-labelledby="bootstrap-title"
      >
        <img className="block size-14" src={logoImg} alt="" width={56} height={56} />

        <h1 className="m-0 text-xl font-semibold text-foreground" id="bootstrap-title">
          Avibe
        </h1>

        <p
          className={
            view.phase === 'failed'
              ? 'm-0 min-h-[42px] max-w-[32ch] text-sm leading-normal text-foreground'
              : 'm-0 min-h-[42px] max-w-[32ch] text-sm leading-normal text-muted'
          }
          role="status"
          aria-live="polite"
        >
          {view.message}
        </p>

        {view.showHint && (
          <p className="-mt-2 mb-0 max-w-[32ch] text-[13px] leading-normal text-muted" aria-live="polite">
            {catalog.slowStart}
          </p>
        )}

        {view.showTrack && (
          <div className="h-[3px] w-full overflow-hidden rounded-full bg-border" aria-hidden="true">
            <span
              className={
                view.phase === 'ready'
                  ? 'block h-full w-full rounded-full bg-primary'
                  : 'block h-full w-2/5 translate-x-3/4 rounded-full bg-primary'
              }
            />
          </div>
        )}

        {view.origin !== null && (
          <p className="m-0 min-h-[18px]">
            <code className="font-mono text-xs text-muted select-text">{view.origin}</code>
          </p>
        )}

        {view.showActions && (
          <div className="flex min-h-[38px] items-center justify-center gap-2.5">
            {view.showRetry && (
              <button
                type="button"
                className="mt-1 h-[38px] rounded-lg bg-primary px-5 text-sm font-semibold text-primary-foreground"
              >
                {catalog.retry}
              </button>
            )}
            {view.showHelp && (
              <button
                type="button"
                className="mt-1 h-[38px] rounded-lg border border-border bg-transparent px-5 text-sm font-semibold text-foreground"
              >
                {catalog.installationHelp}
              </button>
            )}
          </div>
        )}
      </section>
    </main>
  );
}
