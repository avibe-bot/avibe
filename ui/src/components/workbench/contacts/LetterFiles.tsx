// What came with a letter, on the chat's own picture and file row. A picture is drawn; every other file can only be
// saved, and never opens here: anybody can write to this address. It all stands on the letter's paper, under a
// hairline: the rows have no box of their own (no card inside a card), and pictures stand side by side where they fit.
import { ChatImage } from '@/components/ui/chat-image';
import { FileCard } from '@/components/ui/file-card';
import { ImageViewerProvider } from '@/components/ui/image-viewer';
import { useImageViewer } from '@/components/ui/image-viewer-context';
import type { LetterFile } from '@/components/workbench/letters/lettersWire';
import { formatBytes } from '@/lib/formatBytes';

import { sanitizeDisplayText } from './friendsModel';

/** Points of all the pictures drawn at once. What is beyond is looked at one by one, or one letter could take the page down. */
const AT_ONCE = 100_000_000;

const urlOf = (file: LetterFile) => (file.id ? `/api/media/${file.id}` : null);

function drawnAtOnce(files: LetterFile[]) {
  let room = AT_ONCE;
  return files.filter((file) => {
    if (!file.picture) return false;
    room -= file.picture.width * file.picture.height;
    return room >= 0;
  });
}

export function LetterFiles({ files, veiled = false }: { files: LetterFile[]; /** Junk, or somebody posing: a picture is what such a letter works with, so it is seen when he asks for it. */ veiled?: boolean }) {
  const drawn = veiled ? [] : drawnAtOnce(files);
  const rows = files.filter((file) => !drawn.includes(file));
  if (files.length === 0) return null;
  return (
    <ImageViewerProvider images={drawn.map((file) => urlOf(file)!)}>
      <div data-letter-files="" className="mt-1 flex flex-col gap-1.5 border-t border-border pt-3">
        {drawn.length > 0 ? (
          <div data-letter-pictures="" className="flex flex-wrap items-end gap-x-2">
            {drawn.map((file) => (
              <ChatImage key={file.id} src={urlOf(file)!} alt={sanitizeDisplayText(file.name)} {...file.picture!} />
            ))}
          </div>
        ) : null}
        {rows.map((file, index) => (
          <Row key={file.id ?? `${index}:${file.name}`} file={file} />
        ))}
      </div>
    </ImageViewerProvider>
  );
}

function Row({ file }: { file: LetterFile }) {
  const viewer = useImageViewer();
  const url = urlOf(file);
  const name = <bdi>{sanitizeDisplayText(file.name)}</bdi>;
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
