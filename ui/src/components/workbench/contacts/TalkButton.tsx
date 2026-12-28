// 「和歪比聊这封」: the letter goes above the box of that partner's chat, like a quoted message. Nothing is sent.
import { MessageSquareQuote } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';

import { CARD_BUTTON } from './contactsPrimitives';

export function TalkButton({ partner, onTalk }: { partner: string; onTalk: () => void }) {
  const { t } = useTranslation();
  return (
    <Button type="button" variant="secondary" size="sm" className={`self-start ${CARD_BUTTON}`} onClick={onTalk}>
      <MessageSquareQuote aria-hidden="true" />
      {t('contacts.mail.talk', { partner })}
    </Button>
  );
}
