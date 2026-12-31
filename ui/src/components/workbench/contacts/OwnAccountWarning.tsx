// An Avibe stands in his account and he says it is not his: somebody else may be signed in there. That is the one
// thing letters cannot settle for him, so it is said wherever he gave that answer, with the way to look.
import { ExternalLink } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';

import { CARD_BUTTON } from './contactsPrimitives';

export function OwnAccountWarning({ accountHref = null, isOwner = true }: { accountHref?: string | null; isOwner?: boolean }) {
  const { t } = useTranslation();
  return (
    <>
      <p role="alert" className="text-gold-ink">
        {t(isOwner ? 'contacts.own.gone.warning' : 'contacts.own.gone.warningManager')}
      </p>
      {isOwner && accountHref ? (
        <Button variant="secondary" size="sm" className={CARD_BUTTON} asChild>
          <a href={accountHref} target="_blank" rel="noopener noreferrer">
            <ExternalLink aria-hidden="true" />
            {t('contacts.own.gone.seeAccount')}
          </a>
        </Button>
      ) : null}
    </>
  );
}
