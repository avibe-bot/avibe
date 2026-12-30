// Pure presentational view for a partner's settings rows: 声音 (SCRATCH, the voice lab), 记忆文件夹 and 聊天应用.
// Reuses ContactsGroup and ContactsActionLink from `workbench/contacts/contactsPrimitives.tsx`.
// ui/design: agents/partner-settings-rows/*
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight } from 'lucide-react';
import clsx from 'clsx';

import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { ContactsActionLink, ContactsGroup } from '@/components/workbench/contacts/contactsPrimitives';

import type { PartnerVoiceEntry } from './partnerVoice';
import type { PartnerChatAppsModel, PartnerMemoryFolderModel } from './partnerSettingsModel';

export interface PartnerSettingsRowsProps {
  memoryFolder: PartnerMemoryFolderModel;
  chatApps: PartnerChatAppsModel;
  onNavigate?: (href: string) => void;
  /** Optional handler for plain clicks on 记忆文件夹 (e.g. desktop Files window launch). */
  onOpenMemoryFolder?: (path: string, href: string) => void;
  /** SCRATCH (the voice lab): the voice it speaks with, first of the rows; a tap opens its sheet. */
  voice?: PartnerVoiceEntry | null;
}

/** Splits a full filesystem path into a truncatable prefix and a fixed trailing `/<handle>`
 *  segment so middle truncation always keeps the partner's handle visible at the end without
 *  relying on RTL BiDi hacks or inventing `~/`. */
function splitPathForMiddleEllipsis(fullPath: string): { head: string; tail: string } | null {
  const trimmed = fullPath.replace(/[/\\]+$/, '');
  const sepIndex = Math.max(trimmed.lastIndexOf('/'), trimmed.lastIndexOf('\\'));
  if (sepIndex <= 0) return null;
  const head = fullPath.slice(0, sepIndex);
  const tail = fullPath.slice(sepIndex);
  if (!head || !tail) return null;
  return { head, tail };
}

function PartnerDoorRow({
  label,
  value,
  href,
  onNavigate,
  loading = false,
  dataAttr,
  onSelect,
}: {
  label: string;
  value?: ReactNode;
  href: string | null;
  onNavigate?: (href: string) => void;
  loading?: boolean;
  dataAttr: 'memory-folder' | 'chat-apps';
  /** A row that opens something on this page instead of leading to another. */
  onSelect?: () => void;
}) {
  const { t } = useTranslation();
  const body = (
    <>
      <span className="min-w-0 shrink-0 text-[13px] font-medium text-foreground">{label}</span>
      <span className="flex min-w-0 flex-1 items-center justify-end gap-1.5">
        {loading ? (
          <SkeletonShimmer label={t('common.loading')} className="flex justify-end">
            <Skeleton className="h-3.5 w-28" />
          </SkeletonShimmer>
        ) : (
          value
        )}
        {href || onSelect ? <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" /> : null}
      </span>
    </>
  );

  const rowClass = clsx(
    'flex min-h-11 w-full items-center justify-between gap-3 px-3.5 py-2.5 text-left',
    (href || onSelect) && 'transition-colors hover:bg-surface-wash active:bg-surface-wash',
  );

  if (onSelect) {
    return (
      <button type="button" data-partner-voice="" onClick={onSelect} className={clsx(rowClass, 'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring')}>
        {body}
      </button>
    );
  }

  const dataProps = dataAttr === 'memory-folder'
    ? { 'data-partner-memory-folder': '' }
    : { 'data-partner-chat-apps': '' };

  if (href) {
    return (
      <div {...dataProps}>
        <ContactsActionLink href={href} onNavigate={onNavigate} className={rowClass}>
          {body}
        </ContactsActionLink>
      </div>
    );
  }

  return (
    <div {...dataProps} className={rowClass}>
      {body}
    </div>
  );
}

export function PartnerSettingsRows({
  memoryFolder,
  chatApps,
  onNavigate,
  onOpenMemoryFolder,
  voice = null,
}: PartnerSettingsRowsProps) {
  const { t } = useTranslation();
  const showMemory = memoryFolder.kind !== 'hidden';
  const showChatApps = chatApps.kind !== 'hidden';
  if (!voice && !showMemory && !showChatApps) return null;

  const pathParts = memoryFolder.kind === 'ready'
    ? splitPathForMiddleEllipsis(memoryFolder.path)
    : null;

  return (
    <ContactsGroup>
      {voice && (
        // What it is like comes before where it keeps things and where it is reached.
        <PartnerDoorRow
          dataAttr="memory-folder"
          label={t('contacts.voice.entry')}
          href={null}
          onSelect={voice.onOpen}
          value={<span className="min-w-0 truncate text-xs text-muted">{voice.name}</span>}
        />
      )}
      {showMemory && (
        <PartnerDoorRow
          dataAttr="memory-folder"
          label={t('bots.settings.memoryFolder')}
          loading={memoryFolder.kind === 'loading'}
          href={memoryFolder.kind === 'ready' ? memoryFolder.href : null}
          onNavigate={
            memoryFolder.kind === 'ready' && onOpenMemoryFolder
              ? (href) => onOpenMemoryFolder(memoryFolder.path, href)
              : onNavigate
          }
          value={
            memoryFolder.kind === 'ready' ? (
              pathParts ? (
                <span
                  title={memoryFolder.path}
                  className="flex min-w-0 max-w-full items-baseline justify-end font-mono text-xs text-muted"
                >
                  <span className="min-w-0 truncate">{pathParts.head}</span>
                  <span className="shrink-0">{pathParts.tail}</span>
                </span>
              ) : (
                <span
                  title={memoryFolder.path}
                  className="min-w-0 truncate font-mono text-xs text-muted"
                >
                  {memoryFolder.path}
                </span>
              )
            ) : memoryFolder.kind === 'unavailable' ? (
              <span className="truncate text-xs text-muted">{memoryFolder.text}</span>
            ) : null
          }
        />
      )}
      {showChatApps && (
        <PartnerDoorRow
          dataAttr="chat-apps"
          label={t('bots.settings.chatApps')}
          loading={chatApps.kind === 'loading'}
          href={chatApps.kind === 'loading' ? null : chatApps.href}
          onNavigate={onNavigate}
          value={
            chatApps.kind !== 'loading' ? (
              <span className="min-w-0 truncate text-xs text-muted">{chatApps.text}</span>
            ) : null
          }
        />
      )}
    </ContactsGroup>
  );
}
