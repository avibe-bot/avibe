// The words of an ordinary mail (incoming or outgoing): plain text, never Markdown, never a link. (Letters between
// Avibes use `Markdown` with `untrusted` instead.) avibe.bot marks a link in an incoming ordinary mail whose words
// name another place than it leads to. What is said about it stands apart from the letter's own words, or anybody could
// write the same sentence.
import { useTranslation } from 'react-i18next';

const MARK = /\(≠ (https?:\/\/[^\s()]+)\)/;

export function LetterText({ text, marked }: { text: string; marked: boolean }) {
  const { t } = useTranslation();
  if (!marked) return <bdi>{text}</bdi>;
  return (
    <bdi>
      {text.split(MARK).map((part, i) =>
        i % 2 ? (
          <bdi key={i} data-link-remark="" className="break-all rounded bg-field px-1 py-0.5 text-xs font-medium text-gold-ink">
            {t('contacts.mailFriends.paper.reallyOpens', { url: part, interpolation: { escapeValue: false } })}
          </bdi>
        ) : (
          part
        ),
      )}
    </bdi>
  );
}
