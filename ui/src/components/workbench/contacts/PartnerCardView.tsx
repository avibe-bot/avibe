// A partner's card (props only): who it is, what it is doing, what may interrupt it (when supported),
// what it waits on, and running Sessions it started.
// ui/design: abilities/contacts/partner-card
import { Fragment, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronLeft } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import type { BotCardWait } from '@/lib/apiClient/types';

import type { PartnerCardModel, PartnerCardOwnLine } from './contactsModel';
import {
  ContactsActionLink,
  ContactsGroup,
  ContactsMoreRow,
  ContactsValueRow,
  PartnerCardBodySkeleton,
} from './contactsPrimitives';

export interface PartnerCardViewProps {
  /** Resolved partner card model; `null` while the partner itself is still loading or not found. */
  model: PartnerCardModel | null;
  /** True while the first card read for this partner is in flight. */
  loading?: boolean;
  /** Non-null when the card read failed (last known values remain visible). */
  error?: string | null;
  /** Phone back control ("< 通讯录"). Omitted on desktop split view. */
  onBack?: () => void;
  /** SPA navigator for links (打开对话, 它的设置, 全部 N 件, 正在跑的会话). */
  onNavigate?: (href: string) => void;
  /** Renders one wait row from P3 (`workbench/waits/`). Omitted until P3's row is wired in. */
  renderWaitRow?: (wait: BotCardWait) => ReactNode;
  /** Reserved slot for the later 「邮箱」 line; renders nothing when absent. */
  emailSlot?: ReactNode;
}

/** A partner's own words, plain text only (no Markdown, no links), with optional relative timestamp. */
function OwnBlock({ own }: { own: PartnerCardOwnLine }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col gap-1.5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
      <p className="whitespace-pre-wrap break-words text-base leading-relaxed text-foreground">
        {own.text}
      </p>
      <span className="text-xs text-muted">
        {own.when
          ? t('contacts.card.writtenByItselfWithTime', { time: own.when })
          : t('contacts.card.writtenByItself')}
      </span>
    </div>
  );
}

export function PartnerCardView({
  model,
  loading = false,
  error = null,
  onBack,
  onNavigate,
  renderWaitRow,
  emailSlot,
}: PartnerCardViewProps) {
  const { t } = useTranslation();

  if (!model) {
    return (
      <div className="flex w-full flex-col gap-5">
        {onBack ? <PhoneCardBackButton onBack={onBack} /> : null}
        {loading ? (
          <PartnerCardBodySkeleton label={t('common.loading')} />
        ) : (
          <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
            {error ?? t('contacts.card.notFound')}
          </div>
        )}
      </div>
    );
  }

  const showWaits = Boolean(model.waits && model.waits.items.length > 0 && renderWaitRow);

  return (
    <div className="flex w-full flex-col gap-5">
      {onBack ? <PhoneCardBackButton onBack={onBack} /> : null}

      {model.failedTurn ? (
        <div
          role="alert"
          className="flex flex-col gap-2.5 rounded-xl border border-pink/40 bg-surface px-4 py-3.5 shadow-elevation-0"
        >
          <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-destructive-ink">
            {model.failedTurn.message}
          </p>
          <div className="flex items-center justify-between gap-2">
            {model.failedTurn.when ? (
              <span className="text-xs text-muted">{model.failedTurn.when}</span>
            ) : (
              <span />
            )}
            <Button variant="secondary" size="xs" asChild>
              <ContactsActionLink href={model.conversationHref} onNavigate={onNavigate}>
                {t('contacts.card.openConversation')}
              </ContactsActionLink>
            </Button>
          </div>
        </div>
      ) : null}

      <div className="flex items-center gap-3.5">
        <BotAvatar avatar={model.avatar} name={model.displayName} size={56} />
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2 className="truncate text-xl font-bold leading-tight text-foreground">
            {model.displayName}
          </h2>
          {model.role ? (
            <span className="text-sm leading-relaxed text-muted">{model.role}</span>
          ) : null}
        </div>
      </div>

      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" size="sm" asChild>
          <ContactsActionLink href={model.conversationHref} onNavigate={onNavigate}>
            {t('contacts.card.openConversation')}
          </ContactsActionLink>
        </Button>
        {model.settingsHref ? (
          <Button variant="secondary" size="sm" asChild>
            <ContactsActionLink href={model.settingsHref} onNavigate={onNavigate}>
              {t('contacts.card.settings')}
            </ContactsActionLink>
          </Button>
        ) : null}
      </div>

      {error ? (
        <div
          role="status"
          className="rounded-xl border border-pink/40 bg-surface px-4 py-3 text-xs leading-relaxed text-destructive-ink shadow-elevation-0"
        >
          {error}
        </div>
      ) : null}

      {loading ? <PartnerCardBodySkeleton label={t('common.loading')} /> : null}

      {model.doing ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.doing')} />
          <OwnBlock own={model.doing} />
        </section>
      ) : null}

      {model.interrupt ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.interrupt')} />
          {model.interrupt.kind === 'written' ? (
            <>
              <OwnBlock own={model.interrupt} />
              <p className="px-1 pt-0.5 text-xs leading-relaxed text-muted">
                {t('contacts.card.interruptHint')}
              </p>
            </>
          ) : (
            <div className="rounded-xl border border-dashed border-border-strong px-4 py-4 text-sm leading-relaxed text-muted">
              {t('contacts.card.interruptEmpty')}
            </div>
          )}
        </section>
      ) : null}

      {emailSlot ?? null}

      {showWaits && model.waits ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.waits')} />
          <ContactsGroup>
            {model.waits.items.map((wait) => (
              <Fragment key={`${wait.kind}:${wait.id}`}>{renderWaitRow!(wait)}</Fragment>
            ))}
            {model.waits.total > model.waits.items.length ? (
              <ContactsMoreRow href={model.waits.allHref} onNavigate={onNavigate}>
                {t('contacts.card.allWaits', { count: model.waits.total })}
              </ContactsMoreRow>
            ) : null}
          </ContactsGroup>
        </section>
      ) : null}

      {model.running ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.deals')} />
          <ContactsGroup>
            <ContactsValueRow
              label={t('contacts.card.runningSessions')}
              value={String(model.running.count)}
              href={model.running.href}
              onNavigate={onNavigate}
            />
          </ContactsGroup>
        </section>
      ) : null}
    </div>
  );
}

function PhoneCardBackButton({ onBack }: { onBack: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{t('contacts.title')}</span>
    </button>
  );
}
