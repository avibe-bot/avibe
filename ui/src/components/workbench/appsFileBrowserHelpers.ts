import {
  Braces,
  FileCode2,
  FileText,
  File as FileIcon,
  Folder,
  Hash,
  Image as ImageIcon,
  type LucideIcon,
} from 'lucide-react';

import type { FsEntry } from '../../lib/filesApi';

// A code-file extension → its accent + glyph (the colored type icons; ui/design: apps/file-browser/window).
const EXT_ICON: Record<string, { Icon: LucideIcon; color: string }> = {
  ts: { Icon: FileCode2, color: 'var(--cyan)' },
  tsx: { Icon: FileCode2, color: 'var(--cyan)' },
  js: { Icon: FileCode2, color: 'var(--gold)' },
  jsx: { Icon: FileCode2, color: 'var(--gold)' },
  json: { Icon: Braces, color: 'var(--gold)' },
  css: { Icon: Hash, color: 'var(--violet)' },
  scss: { Icon: Hash, color: 'var(--violet)' },
  md: { Icon: FileText, color: 'var(--mint)' },
  markdown: { Icon: FileText, color: 'var(--mint)' },
  png: { Icon: ImageIcon, color: 'var(--muted)' },
  jpg: { Icon: ImageIcon, color: 'var(--muted)' },
  jpeg: { Icon: ImageIcon, color: 'var(--muted)' },
  svg: { Icon: ImageIcon, color: 'var(--muted)' },
};

const DIR_ICON = { Icon: Folder, color: 'var(--cyan)' };
const DEFAULT_FILE_ICON = { Icon: FileIcon, color: 'var(--muted)' };

export function entryIconFor(isDir: boolean, ext: string): { Icon: LucideIcon; color: string } {
  if (isDir) return DIR_ICON;
  return EXT_ICON[ext.toLowerCase()] ?? DEFAULT_FILE_ICON;
}

// One row in the listing OR the recursive-search results. `full` is the absolute path; `dir` is its
// parent (where rename/delete/move resolve); `rel` (search hits only) is the path relative to the
// search root, so a nested hit can show the folder it lives in; `matchCount` (content-search hits
// only) is how many matches the file had, shown as a small chip on the row.
export type RowItem = { entry: FsEntry; full: string; dir: string; rel?: string; matchCount?: number };

export type PreparedRowItem = RowItem & {
  isDir: boolean;
  folder: string;
  sizeLabel: string;
  mtimeLabel: string;
};

export function formatSize(n: number | null): string {
  if (n == null) return '—';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// Reusing Intl.DateTimeFormat instances avoids constructing 2 locale formatters per row per render.
const SAME_YEAR_DATE_FORMAT = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' });
const OTHER_YEAR_DATE_FORMAT = new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
const TIME_FORMAT = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' });

export function formatMtime(seconds: number | null, currentYear = new Date().getFullYear()): string {
  if (seconds == null) return '—';
  // The backend returns mtime in SECONDS (st_mtime_ns / 1e9); Date expects milliseconds.
  const d = new Date(seconds * 1000);
  const date = (d.getFullYear() === currentYear ? SAME_YEAR_DATE_FORMAT : OTHER_YEAR_DATE_FORMAT).format(d);
  const time = TIME_FORMAT.format(d);
  return `${date} ${time}`;
}

// The folder an entry lives in, relative to the search root (for search-result rows). Empty for a
// direct child of the search root (rel is just the name).
export function relFolder(rel: string | undefined): string {
  if (!rel || !rel.includes('/')) return '';
  return rel.slice(0, rel.lastIndexOf('/'));
}

export function prepareRowItem(item: RowItem, currentYear: number): PreparedRowItem {
  const isDir = item.entry.kind === 'dir';
  return {
    ...item,
    isDir,
    folder: relFolder(item.rel),
    sizeLabel: isDir ? '—' : formatSize(item.entry.size),
    mtimeLabel: formatMtime(item.entry.mtime, currentYear),
  };
}
