// An ask's subject, as a row and a line show it. A message's subject is its author's words. A request to the
// Vault has none: the system writes it from the request, the shipped word for its type and then the secret's
// name in the type a name is set in everywhere. Props only.
import type { Ask } from './asks';
import { type Lang, t } from './copy';

export function Subject({ ask, lang = 'zh' }: { ask: Ask; lang?: Lang }) {
  if (!ask.vault || ask.vault.name === null) return <>{ask.subject}</>;
  return (
    <>
      {t(lang, `live.vault.${ask.vault.type}`)}
      <span aria-hidden className="mx-1.5 font-normal text-muted">
        ·
      </span>
      <span className="break-all font-mono">{ask.vault.name}</span>
    </>
  );
}
