// What came with a letter, on the chat's own picture and file row. A picture is drawn; every other file can only be
// saved, and never opens here: anybody can write to this address. It all stands on the letter's paper, under a
// hairline: the rows have no box of their own (no card inside a card), and pictures stand side by side where they fit.
import { useEffect, useState } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { CloudDownload, FileX } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { ChatImage } from '@/components/ui/chat-image';
import { FileCard } from '@/components/ui/file-card';
import { ImageViewerProvider } from '@/components/ui/image-viewer';
import { useImageViewer } from '@/components/ui/image-viewer-context';
import { defaultFriendsClient } from '@/components/workbench/letters/friendsApi';
import type { LargeFile, LetterFile } from '@/components/workbench/letters/lettersWire';
import { formatBytes } from '@/lib/formatBytes';

import { drawnAtOnce } from './drawnAtOnce';
import { sanitizeDisplayText } from './friendsModel';

const urlOf = (file: LetterFile) => (file.id ? `/api/media/${file.id}` : null);

const whichOf = (file: { name: string; size: number }) => `${file.size}:${file.name}`;

export interface LetterFilesProps {
  files: LetterFile[];
  /** Junk, or somebody posing: a picture is what such a letter works with, so it is seen when he asks for it. */
  veiled?: boolean;
  /** 1-based positions of pictures already drawn inline in formatted mail HTML (never duplicated as thumbnails). */
  inText?: ReadonlySet<number>;
  /** The letter is one of ours to another Avibe: a file whose bytes are not kept here is still where the partner had it, not lost. */
  ours?: boolean;
  /** E19: list every file by name and size under the letter, including pictures and inline images. */
  listEveryFile?: boolean;
  /** Files too large for the letter, that are not here. */
  later?: LargeFile[];
  until?: string | null;
  letterId?: string;
  onChanged?: () => void;
}

export function LetterFiles({
  files,
  veiled = false,
  inText,
  ours = false,
  listEveryFile = false,
  later = [],
  until = null,
  letterId,
  onChanged,
}: LetterFilesProps) {
  // What he fetched while the page is open stays the row it was: nothing jumps up among the pictures under his finger.
  const [waited, setWaited] = useState<readonly string[]>([]);
  const fresh = later.map(whichOf).filter((which) => !waited.includes(which));
  if (fresh.length > 0) setWaited([...waited, ...fresh]);
  const notInText = files.filter((file, index) => !waited.includes(whichOf(file)) && !inText?.has(index + 1));
  const drawn = veiled ? [] : drawnAtOnce(notInText);
  const rows = listEveryFile ? files : files.filter((file) => !drawn.includes(file));
  if (files.length === 0 && later.length === 0) return null;
  const viewerImages = listEveryFile
    ? files.filter((file) => file.picture && urlOf(file)).map((file) => urlOf(file)!)
    : drawn.map((file) => urlOf(file)!);
  return (
    <ImageViewerProvider images={viewerImages}>
      <div data-letter-files="" className="mt-1 flex flex-col gap-1.5 border-t border-border pt-3">
        {drawn.length > 0 ? (
          <div data-letter-pictures="" className="flex flex-wrap items-end gap-x-2">
            {drawn.map((file) => (
              <ChatImage key={file.id} src={urlOf(file)!} alt={sanitizeDisplayText(file.name)} {...file.picture!} />
            ))}
          </div>
        ) : null}
        {rows.map((file, index) => (
          <Row key={file.id ?? `${index}:${file.name}`} file={file} ours={ours} />
        ))}
        {later.length > 0 ? <Later later={later} until={until} letterId={letterId} onChanged={onChanged} /> : null}
      </div>
    </ImageViewerProvider>
  );
}

/** As the file card says it: kind and size. */
function metaLine({ name, size }: LargeFile) {
  const kind = /\.([a-z0-9]{1,8})$/i.exec(name)?.[1].toUpperCase();
  return [kind, formatBytes(size)].filter(Boolean).join(' · ');
}

/** How much of it is here, in hundredths. Never all of it before it stands there. */
const fetched = ({ here = 0, size }: LargeFile) => Math.min(99, Math.floor((here / Math.max(size, 1)) * 100));

/** Why it is not fetched, or not now: a line of its own under the name, for it is about this file alone. */
function whyNot(file: LargeFile, t: TFunction): string | null {
  const { state, need, noRoom } = file;
  if (stopped(file)) return t('contacts.mailFriends.paper.fetchRests', { part: fetched(file) });
  if (state === 'no_room') return t('contacts.mailFriends.paper.noRoom', { size: formatBytes(need) });
  if (state === 'gone') return t(noRoom ? 'contacts.mailFriends.paper.goneNoRoom' : 'contacts.mailFriends.paper.fetchGone');
  if (state === 'again') return t('contacts.mailFriends.paper.sendAgain');
  return state === 'program' ? t('contacts.mailFriends.paper.program') : null;
}

/** Under way, but nothing moves. It goes on by itself. */
const stopped = ({ state, rests }: LargeFile) => state === 'coming' && rests === true;

const never = ({ state }: LargeFile) => state === 'gone' || state === 'again' || state === 'program';

const DAY = 86_400_000;
const LOOK_AGAIN = 3000;

/** What waits at avibe.bot. A tap brings it; while something is on its way the letter is read again and again. */
function Later({ later, until, letterId, onChanged }: Required<Pick<LetterFilesProps, 'later' | 'until'>> & Pick<LetterFilesProps, 'letterId' | 'onChanged'>) {
  const { t } = useTranslation();
  // What he asked for since the letter was last read. The next reading says it itself.
  const [asked, setAsked] = useState<{ read: LargeFile[]; ns: readonly number[] }>({ read: later, ns: [] });
  const since = asked.read === later ? asked.ns : [];
  const [failed, setFailed] = useState(false);
  const [openedAt] = useState(() => Date.now());
  const rows = later.map((file) => (file.state === 'waits' && since.includes(file.n) ? { ...file, state: 'coming' as const } : file));
  // Where nothing moves, the page's own reading now and then is enough.
  const coming = rows.some((file) => file.state === 'coming' && !stopped(file));

  useEffect(() => {
    if (!coming || !onChanged) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') onChanged();
    }, LOOK_AGAIN);
    return () => window.clearInterval(timer);
  }, [coming, onChanged]);

  const bring = async (n: number) => {
    setFailed(false);
    setAsked({ read: later, ns: [...since, n] });
    try {
      await defaultFriendsClient.fetchFile({ id: letterId!, n: String(n) });
      onChanged?.();
    } catch {
      setAsked((before) => ({ ...before, ns: before.ns.filter((other) => other !== n) }));
      setFailed(true);
    }
  };

  // Whole days that are left for certain. 0: less than one.
  const days = until ? Math.floor((Date.parse(until) - openedAt) / DAY) : null;
  return (
    <>
      {rows.map((file) => (
        <div key={file.n} data-large-file={file.state} className="my-1 flex min-w-0 items-center gap-3">
          {/* What will not be fetched looks like a file that stayed behind, and offers nothing. */}
          <span className={clsx('grid size-10 shrink-0 place-items-center rounded-lg text-muted', never(file) ? 'border border-dashed border-border-strong' : 'bg-field')}>
            {never(file) ? <FileX aria-hidden="true" className="size-5" /> : <CloudDownload aria-hidden="true" className="size-5" />}
          </span>
          <span className="flex min-w-0 flex-1 flex-col">
            <bdi className={clsx('truncate text-[13px] font-semibold', never(file) ? 'text-muted' : 'text-foreground')}>{sanitizeDisplayText(file.name)}</bdi>
            <span data-not-words="" className="font-mono text-[10px] text-muted">{metaLine(file)}</span>
            {whyNot(file, t) ? (
              <span data-large-file-why="" role="status" className={clsx('mt-0.5 text-xs leading-relaxed', file.state === 'no_room' ? 'text-gold-ink' : 'text-muted')}>{whyNot(file, t)}</span>
            ) : null}
          </span>
          {whyNot(file, t) ? null : file.state === 'waits' ? (
            <Button type="button" variant="secondary" size="xs" className="shrink-0" disabled={!letterId} onClick={() => void bring(file.n)}>
              {t('contacts.mailFriends.paper.fetch')}
            </Button>
          ) : (
            <span role="status" className="shrink-0 text-xs text-muted">
              {fetched(file) ? t('contacts.mailFriends.paper.fetchingPart', { part: fetched(file) }) : t('contacts.mailFriends.paper.fetching')}
            </span>
          )}
        </div>
      ))}
      {failed ? (
        <p role="alert" className="text-xs leading-relaxed text-destructive-ink">{t('contacts.mailFriends.paper.fetchFailed')}</p>
      ) : null}
      {days !== null && days >= 0 && rows.some((file) => file.state === 'waits' || file.state === 'no_room' || stopped(file)) ? (
        <p className="text-xs leading-relaxed text-muted">
          {days > 0 ? t('contacts.mailFriends.paper.fetchUntil', { count: days }) : t('contacts.mailFriends.paper.fetchUntilToday')}
        </p>
      ) : null}
    </>
  );
}

function Row({ file, ours }: { file: LetterFile; ours: boolean }) {
  const viewer = useImageViewer();
  const url = urlOf(file);
  const name = <bdi>{sanitizeDisplayText(file.name)}</bdi>;
  if (!url && ours) return <FileCard plain known={{ size: file.size }}>{name}</FileCard>;
  if (!url) {
    // Its letter is here, the file no longer.
    return (
      <span className="flex min-w-0 items-baseline gap-2 text-sm text-muted">
        <span className="min-w-0 truncate">{name}</span>
        <span className="shrink-0 text-xs">{formatBytes(file.size)}</span>
      </span>
    );
  }
  return (
    <FileCard plain href={url} known={{ size: file.size, onLook: file.picture ? () => viewer?.open(url, { isolated: true }) : undefined }}>
      {name}
    </FileCard>
  );
}
