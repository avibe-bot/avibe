// Single-pass reader for formatted outgoing ordinary mail HTML (mail contract, E10, E13, E17–E19).
// Matches `core/mail_html.py` `check` and `avibe-bot-backend/lib/mail/outgoing/html.ts` `takes`
// character-for-character: never uses dangerouslySetInnerHTML or DOMParser, and returns `null`
// at the first deviation so the caller shows the whole string verbatim as plain text.
import { createElement, Fragment, type CSSProperties, type ReactNode } from 'react';

import { ChatImage } from '@/components/ui/chat-image';
import type { LetterFile } from '@/components/workbench/letters/lettersWire';

import { sanitizeDisplayText } from '../friendsModel';

const SIZE = 128 * 1024;
const DEPTH = 26;
const TOKEN = /<(\/?)(p|strong|em|del|h1|h2|h3|h4|ul|ol|li|blockquote|pre|code|table|thead|tbody|tr|th|td|a)(?: (value|href)="((?:[^"<>&]|&(?:amp|lt|gt|quot);)*)")?>|<(br|hr)>|([^<>&"]+)|(&(?:amp|lt|gt|quot);)|<(img) src="cid:([1-9][0-9]{0,2})" alt="((?:[^"<>&]|&(?:amp|lt|gt|quot);)*)">/y;
const HREF = /^(?:https?:\/\/[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:[/?#](?:(?![\\"<>])[!-~])*)?|mailto:(?:(?![\\"<>?@])[!-~])+@[A-Za-z0-9.-]+)$/;
const BEHIND = /^ \(((?:[^<>()]|\([^<>()]*\))*)\)/;

/** Rejects bidi controls, zero-width invisibles (not ZWJ/ZWNJ), and control chars other than \t and \n. */
function hasUnseenChar(str: string): boolean {
  for (let i = 0; i < str.length; i += 1) {
    const c = str.charCodeAt(i);
    if (
      c <= 0x08
      || (c >= 0x0b && c <= 0x1f)
      || (c >= 0x7f && c <= 0x9f)
      || c === 0x061c
      || c === 0x200b
      || c === 0x200e
      || c === 0x200f
      || (c >= 0x2028 && c <= 0x202e)
      || (c >= 0x2060 && c <= 0x2069)
      || c === 0xfeff
    ) {
      return true;
    }
  }
  return false;
}

type PairedTag =
  | 'p' | 'strong' | 'em' | 'del' | 'h1' | 'h2' | 'h3' | 'h4'
  | 'ul' | 'ol' | 'li' | 'blockquote' | 'pre' | 'code'
  | 'table' | 'thead' | 'tbody' | 'tr' | 'th' | 'td' | 'a';
type VoidTag = 'br' | 'hr';

const tagSet = (names: string) => new Set(names.split(' '));
const BLOCKS = tagSet('p h1 h2 h3 h4 ul ol blockquote pre table hr');
const INLINES = new Set([...tagSet('strong em del code a br'), '']);
const WITHIN: Record<string, ReadonlySet<string>> = {
  '': BLOCKS,
  blockquote: BLOCKS,
  li: new Set([...BLOCKS, ...INLINES]),
  ul: tagSet('li'),
  ol: tagSet('li'),
  table: tagSet('thead tbody'),
  thead: tagSet('tr'),
  tbody: tagSet('tr'),
  tr: tagSet('th td'),
  pre: tagSet('code'),
  code: new Set(['']),
};
const PLAIN_SPACED = tagSet('p h1 h2 h3 h4 ul ol li blockquote pre table thead tbody tr th td br hr');

const ENTITIES: Record<string, string> = { '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"' };
const unescapeEntities = (raw: string) => raw.replace(/&(?:amp|lt|gt|quot);/g, (sign) => ENTITIES[sign]);
const stripTagsAndUnescape = (raw: string) => unescapeEntities(raw.replace(/<[^>]*>/g, ''));

const utf8Encoder = new TextEncoder();
const utf8Decoder = new TextDecoder('utf-8', { fatal: false });

function isWellFormedUtf16(str: string): boolean {
  for (let i = 0; i < str.length; i += 1) {
    const code = str.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      if (i + 1 >= str.length) return false;
      const next = str.charCodeAt(i + 1);
      if (next < 0xdc00 || next > 0xdfff) return false;
      i += 1;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return false;
    }
  }
  return true;
}

function decodePercent(url: string): string {
  return url.replace(/(?:%[0-9A-Fa-f]{2})+/g, (run) => {
    const bytes = new Uint8Array(run.length / 3);
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Number.parseInt(run.slice(i * 3 + 1, i * 3 + 3), 16);
    }
    return utf8Decoder.decode(bytes);
  });
}

type MailHtmlNode =
  | string
  | { kind: 'void'; tag: VoidTag }
  | { kind: 'img'; file: LetterFile; alt: string }
  | { kind: 'el'; tag: PairedTag; href?: string; value?: number; children: MailHtmlNode[] };

interface OpenFrame {
  tag: PairedTag;
  href?: string;
  value?: number;
  children: MailHtmlNode[];
}

interface ParsedMailHtml {
  nodes: MailHtmlNode[];
  /** 1-based positions in `files` referenced by `<img src="cid:N">`. */
  inlineFiles: ReadonlySet<number>;
}

function parseMailHtml(page: string, files: readonly LetterFile[] = []): ParsedMailHtml | null {
  if (utf8Encoder.encode(page).byteLength > SIZE || !isWellFormedUtf16(page) || hasUnseenChar(page)) {
    return null;
  }
  const root: MailHtmlNode[] = [];
  const open: OpenFrame[] = [];
  const inlineFiles = new Set<number>();
  let link: { href: string; from: number } | null = null;

  for (let at = 0; at < page.length;) {
    TOKEN.lastIndex = at;
    const found = TOKEN.exec(page);
    if (!found) return null;
    const [whole, close, rawTag, name, value, rawVoid, text, entity, image, imageNum, imageAlt] = found;
    const tag = rawTag as PairedTag | undefined;
    const voidTag = rawVoid as VoidTag | undefined;
    const start = at;
    at += whole.length;

    const parent = open.at(-1)?.tag ?? '';
    const allowed = WITHIN[parent] ?? INLINES;

    if (image) {
      const n = Number(imageNum);
      const file = files[n - 1];
      if (
        link
        || inlineFiles.has(n)
        || !file
        || file.name !== unescapeEntities(imageAlt)
        || !allowed.has('')
        || parent === 'code'
      ) {
        return null;
      }
      inlineFiles.add(n);
      const target = open.at(-1)?.children ?? root;
      target.push({ kind: 'img', file, alt: file.name });
      continue;
    }

    if (!close && !allowed.has(tag ?? voidTag ?? '')) return null;

    if (tag && !close) {
      if (
        (name === 'href') !== (tag === 'a')
        || (name === 'value' && (tag !== 'li' || !/^[0-9]{1,9}$/.test(value)))
        || open.length >= DEPTH
      ) {
        return null;
      }
      const frame: OpenFrame = { tag, children: [] };
      if (tag === 'a') {
        const href = unescapeEntities(value);
        if (link || !HREF.test(href)) return null;
        frame.href = href;
        link = { href, from: at };
      } else if (name === 'value') {
        frame.value = Number(value);
      }
      open.push(frame);
    } else if (tag) {
      if (name) return null;
      const frame = open.pop();
      if (!frame || frame.tag !== tag) return null;
      if (tag === 'a') {
        if (!link) return null;
        const said = stripTagsAndUnescape(page.slice(link.from, start)).trim();
        const url = decodePercent(link.href);
        const same = (shown: string) => {
          const decoded = decodePercent(shown);
          return decoded === url || decoded === url.replace(/^mailto:/, '');
        };
        if (!said) return null;
        if (!same(said)) {
          const behind = BEHIND.exec(page.slice(at, at + 4200));
          if (!behind || !same(unescapeEntities(behind[1]))) return null;
        }
        link = null;
      }
      const target = open.at(-1)?.children ?? root;
      target.push({
        kind: 'el',
        tag: frame.tag,
        ...(frame.href !== undefined ? { href: frame.href } : {}),
        ...(frame.value !== undefined ? { value: frame.value } : {}),
        children: frame.children,
      });
    } else if (voidTag) {
      const target = open.at(-1)?.children ?? root;
      target.push({ kind: 'void', tag: voidTag });
    } else {
      const target = open.at(-1)?.children ?? root;
      target.push(text ?? ENTITIES[entity]);
    }
  }
  return open.length === 0 ? { nodes: root, inlineFiles } : null;
}

function renderNodes(nodes: readonly MailHtmlNode[], prefix = ''): ReactNode[] {
  return nodes.map((node, index) => {
    const key = `${prefix}${index}`;
    if (typeof node === 'string') return node;
    if (node.kind === 'void') return createElement(node.tag, { key });
    if (node.kind === 'img') {
      const cleanAlt = sanitizeDisplayText(node.alt);
      // The file is gone, or no picture any more: its name in words. The rest of the mail is still as it went out.
      if (!node.file.id || !node.file.picture) {
        return <span key={key} className="text-muted">{cleanAlt}</span>;
      }
      return (
        <ChatImage
          key={key}
          src={`/api/media/${node.file.id}`}
          alt={cleanAlt}
          width={node.file.picture.width}
          height={node.file.picture.height}
        />
      );
    }
    const children = renderNodes(node.children, `${key}.`);
    if (node.tag === 'a') {
      return (
        <a
          key={key}
          href={node.href}
          target="_blank"
          rel="noopener noreferrer"
          className="text-cyan-ink underline underline-offset-2 hover:opacity-80"
        >
          {children}
        </a>
      );
    }
    if (node.tag === 'table') {
      return (
        <div key={key} className="vr-table-scroll">
          <table>{children}</table>
        </div>
      );
    }
    if (node.tag === 'ol') {
      // A long number (1986.) stands left of its words via `--vr-ol-indent` so the depth-5+ CSS cap still overrides it.
      const digits = Math.max(1, ...node.children.map((item) => (typeof item !== 'string' && item.kind === 'el' && item.value !== undefined ? String(item.value).length : 1)));
      return createElement(
        'ol',
        {
          key,
          ...(digits > 1
            ? {
                'data-ol-digits': String(digits),
                style: { '--vr-ol-indent': `calc(${digits}ch + 1em)` } as CSSProperties,
              }
            : {}),
        },
        ...children,
      );
    }
    if (node.tag === 'li' && node.value !== undefined) {
      return createElement('li', { key, value: node.value }, ...children);
    }
    return createElement(node.tag, { key }, ...children);
  });
}

function flattenPlain(nodes: readonly MailHtmlNode[], out: string[]): void {
  for (const node of nodes) {
    if (typeof node === 'string') {
      out.push(node);
    } else if (node.kind === 'void') {
      out.push(' ');
    } else if (node.kind === 'img') {
      out.push(' ', node.alt, ' ');
    } else {
      const spaced = PLAIN_SPACED.has(node.tag);
      if (spaced) out.push(' ');
      flattenPlain(node.children, out);
      if (spaced) out.push(' ');
    }
  }
}

export interface ReadMailHtmlResult {
  content: ReactNode;
  /** 1-based file positions drawn inline via `<img src="cid:N">`. */
  inlineFiles: ReadonlySet<number>;
}

/** Validate `page` against E13/E17 and build React elements + inline picture indices; `null` on violation. */
export function readMailHtmlWithFiles(page: string, files: readonly LetterFile[] = []): ReadMailHtmlResult | null {
  const parsed = parseMailHtml(page, files);
  if (parsed === null) return null;
  return {
    content: createElement(Fragment, null, ...renderNodes(parsed.nodes)),
    inlineFiles: parsed.inlineFiles,
  };
}

/** Validate `page` against E13/E17 and build React elements directly; returns `null` at the first violation. */
export function readMailHtml(page: string, files: readonly LetterFile[] = []): ReactNode | null {
  return readMailHtmlWithFiles(page, files)?.content ?? null;
}

/** Plain words of a valid E13/E17 HTML page for folded rows (no Markdown marks); `null` if refused. */
export function plainMailHtml(page: string, files: readonly LetterFile[] = []): string | null {
  const parsed = parseMailHtml(page, files);
  if (parsed === null) return null;
  const parts: string[] = [];
  flattenPlain(parsed.nodes, parts);
  return parts.join('').replace(/\s+/g, ' ').trim();
}
