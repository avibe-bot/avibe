import { useTranslation } from 'react-i18next';
import { Folder } from 'lucide-react';

import type { MessageSearchMatch, MessageSearchSession } from '../../../context/ApiContext';
import { useBots } from '../../../context/BotsContext';
import { isPartnerTopicId } from '../../../lib/partnerTopicId';
import { useTopicListEnabled } from '../../../lib/topicList/useTopicListEnabled';
import { Badge } from '../../ui/badge';
import { BotFace } from '../bots/BotFace';
import { SearchResultRow } from './SearchResultRow';

type SearchResultGroupProps = {
  session: MessageSearchSession;
  // ``id`` of the currently keyboard-highlighted match (palette navigation).
  selectedId?: string;
  onSelect?: (match: MessageSearchMatch) => void;
};

// A session group: a muted header (folder glyph or partner face + "project · session"
// label + match count) followed by its matching rows. Presentational — selection state
// and navigation are passed through from the consumer.
// An archived session (only reachable with the "include archived" opt-in) gets a
// badge in the header and a dimmed group, so a read-only hit is recognizable
// before it is opened.
export const SearchResultGroup: React.FC<SearchResultGroupProps> = ({
  session,
  selectedId,
  onSelect,
}) => {
  const { t } = useTranslation();
  const { botForHandle, displayName, listed: botsListed } = useBots();
  // A topic may stand in no project: no folder then, and no dash for a name.
  const topics = useTopicListEnabled();
  const projectName = session.project_name?.trim() || session.project_id?.trim() || null;
  const partnerHandle = session.partner?.trim() || null;
  const partnerBot = partnerHandle ? botForHandle(partnerHandle) : undefined;
  const partnerName = partnerBot ? displayName(partnerBot) : null;
  // Mirror /archived (ArchivedChatsPage): show partner face + partner name (with
  // Project behind it) while the partner is in the roster; while the roster is
  // not yet listed keep the Project; once listed confirms removal show title alone.
  const prefixLabel = partnerName
    ? (projectName ? t('archived.partnerInProject', { partner: partnerName, project: projectName }) : partnerName)
    : partnerHandle && botsListed
      ? null
      : (projectName || (topics ? null : '—'));
  const sessionLabel = session.title || session.session_id;

  return (
    <div className={`flex flex-col${session.archived ? ' opacity-70' : ''}`}>
      <div className="flex items-center gap-1.5 px-2.5 py-1.5">
        {partnerBot && partnerName ? (
          <span aria-hidden="true" className="inline-grid size-4 shrink-0 place-items-center">
            <BotFace avatar={partnerBot.avatar} name={partnerName} size={16} inList />
          </span>
        ) : (
          prefixLabel && <Folder className="size-[13px] shrink-0 text-muted" />
        )}
        <span className="min-w-0 flex-1 truncate font-mono text-[11px] font-bold text-muted">
          {prefixLabel && `${prefixLabel} · `}{sessionLabel}
        </span>
        {session.archived && (
          <Badge variant="secondary" className="shrink-0 px-1.5 py-0 text-[10px] font-bold">
            {t(isPartnerTopicId(session.session_id) ? 'archived.title' : 'common.archived')}
          </Badge>
        )}
        <span className="shrink-0 font-mono text-[10px] text-muted">{session.matches.length}</span>
      </div>
      <div className="flex flex-col">
        {session.matches.map((match) => (
          <SearchResultRow
            key={match.id}
            match={match}
            selected={selectedId === match.id}
            onSelect={onSelect ? () => onSelect(match) : undefined}
          />
        ))}
      </div>
    </div>
  );
};
