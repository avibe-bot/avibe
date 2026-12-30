import * as React from 'react';
import ReactMarkdown, { type Components, defaultUrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import remarkCjkFriendly from 'remark-cjk-friendly/parseOnly';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Check, Copy, Image as ImageIcon, ImageOff, Quote, WrapText } from 'lucide-react';

import { ChatImage, LinkedImageContent, LinkedImageProvider } from '@/components/ui/chat-image';
import { FileCard } from '@/components/ui/file-card';
import { SecretRequestCard } from '@/components/ui/secret-request-card';
import { CitationBadge } from '@/components/ui/citation-badge';
import {
  findCitation,
  remapCitations,
  remarkCitationSpans,
  type CitationBinding,
  type TextEdit,
} from '@/lib/citations';
import { inAppChatPath } from '@/lib/applicationRoutes';
import { closeQuotes } from '@/lib/messageQuotes';
import { rehypePassages, type MarkedPassage, type markedPassages } from '@/lib/passages';
import type { QuotedSentence } from '@/lib/apiClient/types/sessions';
import { isProxyMediaUrl, readMediaDims } from '@/lib/mediaProxy';
import { isAbsoluteWindowsFileHref, resolveLocalFileLink, type LocalFileLinkTarget } from '@/lib/localFileLinks';
import {
  bindMarkdownSource,
  rehypeSourceSpans,
  remarkDefinitionSpans,
  sourceSpanProps,
} from '@/lib/markdownSource';
import {
  MENTION_LINK_SCHEME,
  linkifyMentions,
  normalizeAgentKey,
  parseMentionHref,
  type AgentReference,
  type MailReference,
  type MentionReference,
  type SessionReference,
} from '@/lib/mentions';
import {
  CHAT_FIND_ACTIVE_MARK_CLASS,
  CHAT_FIND_PASSIVE_MARK_CLASS,
  linkifySecretRequests,
  parseFindRangesAttr,
  rehypeFindHighlights,
  splitTextByFindRanges,
  splitTextForFind,
  type FindHighlightRange,
} from '@/lib/chatFind';
import { shouldShowPlainMarkdown } from '@/lib/markdownBounds';
import { AgentMentionChip } from './agent-mention-chip';
import { BotMentionChip } from './bot-mention-chip';
import { MailMentionChip } from './mail-mention-chip';
import { SessionMentionChip } from './session-mention-chip';
import {
  INVISIBLE_SIGN_RE,
  parseUntrustedLetterUrl,
  readLetter,
  remarkRevealLetterContent,
  stripInvisibleSigns,
  type ParsedUntrustedLetterUrl,
} from '@/lib/letterReading';
import { cn, copyTextToClipboard } from '@/lib/utils';

// Shared markdown renderer. react-markdown + remark-gfm (tables, strikethrough,
// task lists, autolinks); the element styling lives in index.css under
// ``.vr-markdown`` because the project doesn't ship the Tailwind typography
// plugin. Promoted out of ChatPage once a second caller (the agent-config
// editor preview) needed the same renderer — one home for "render markdown the
// Vibe Remote way", so the security-conscious <img> handling is shared too.
// ``interactive`` (default true) keeps the normal chat/editor rendering where
// links and image-links are clickable. Pass ``interactive={false}`` for snippets
// that live inside a clickable row/button (e.g. inbox previews): links render as
// plain text so a nested <a> can't become invalid interactive content or steal
// the row's click.
// ``softBreaks`` (default false) turns a single newline into a hard <br> via
// remark-breaks — CommonMark otherwise collapses a soft break to a space. Enable
// it for as-typed text (the user's own chat messages) so a multi-line prompt
// echoes with its line breaks intact while still formatting explicit markdown;
// leave it off for authored markdown (agent replies) where wrapped lines must
// not sprout stray hard breaks.

// Vault dynamic-ask: an agent reply may contain `$<openAiKey>`. When interactive,
// we rewrite each marker (outside code) to an `avibe-secret:NAME` link that the `a` handler
// renders as an inline SecretRequestCard. Fenced/inline code spans AND indented (≥4-space / tab)
// code lines are left verbatim so a marker shown in any code example never becomes a real
// input card.
const SECRET_LINK_SCHEME = 'avibe-secret';

// The visible text of a rendered link, flattened back to a string. Only a
// citation row persisted before provenance existed is still matched on it (see
// lib/citations); a current one is matched on which link the backend wrote.
function linkText(children: React.ReactNode): string {
  if (typeof children === 'string') return children;
  if (typeof children === 'number') return String(children);
  if (Array.isArray(children)) return children.map(linkText).join('');
  if (React.isValidElement<{ children?: React.ReactNode }>(children)) {
    return linkText(children.props.children);
  }
  return '';
}

// An IPv6 host is REQUIRED to be written in brackets — and `[`/`]` are two of
// the characters mdast-util-to-hast percent-encodes when it turns a parsed
// destination into an href. So `https://[::1]/x` arrives at the href below
// spelled `https://%5B::1%5D/x`, which is not a URL any browser will parse: the
// link is rendered, looks right, and goes nowhere. Put the brackets back — in
// the authority only, never across the rest of the href, and only when the
// platform itself then accepts the result as a URL.
//
// Only for a destination that was WRITTEN with brackets, which is the one thing
// the href no longer says: the same encoder writes a literal `[::1]` and a
// provider's own `%5B::1%5D` as the same characters, so repairing whatever looks
// escaped turned `https://%5B::1%5D/admin` — an address with no host, which this
// renderer should leave exactly as invalid as it arrived — into a live link to
// the loopback interface. `remarkLiteralAuthority` answers that question up in
// the AST, where the parsed destination still exists, and marks the node; this
// runs only for a node it marked.
// Userinfo is part of the authority and may precede the host, so the match
// runs to the last `@` before the path rather than assuming the host is first.
const ENCODED_IPV6_AUTHORITY = /^(https?:\/\/(?:[^/?#]*@)?)(%5B[^/?#]*%5D[^/?#]*)/i;

function repairIpv6Authority(url: string): string {
  const match = ENCODED_IPV6_AUTHORITY.exec(url);
  if (!match) return url;
  const authority = match[2].replace(/%5B/gi, '[').replace(/%5D/gi, ']');
  const repaired = `${match[1]}${authority}${url.slice(match[0].length)}`;
  try {
    // Not a shape check: the browser's own parser decides, so a host it would
    // reject (`https://[nope]/`) stays encoded rather than becoming a new URL.
    new URL(repaired);
  } catch {
    return url;
  }
  return repaired;
}

// The mark `remarkLiteralAuthority` leaves on a node whose destination was
// written with a literal bracketed host. It is read back off the hast element
// react-markdown hands `urlTransform`, so the qualification travels with the
// occurrence rather than with the URL text — two links in one message may spell
// the same href and disagree about this.
const LITERAL_AUTHORITY = 'dataLiteralAuthority';

type MdastNode = {
  type?: string;
  url?: unknown;
  identifier?: unknown;
  data?: { hProperties?: Record<string, unknown> };
  children?: unknown;
};

function eachMdastNode(node: MdastNode, visit: (node: MdastNode) => void): void {
  visit(node);
  if (!Array.isArray(node.children)) return;
  for (const child of node.children) eachMdastNode(child as MdastNode, visit);
}

// Whether a destination, as the Markdown parser resolved it and before anything
// spelled it as a URI, wraps its host in literal brackets. Both ends have to be
// literal: a mixed wrapper (`[::1%5D`) is not a bracketed host with an escape in
// it, it is a host that was never bracketed, and promoting half of it into
// syntax invents an address out of the other half. The boundaries are read the
// same way a URL parser reads them — `/?#` end the authority, the LAST `@`
// starts the host — and none of those characters are touched by URI spelling,
// so both ends of the pipeline see them in the same places.
function hasLiteralAuthorityBrackets(url: string): boolean {
  const colon = url.indexOf(':');
  if (colon < 0) return false;
  const afterScheme = url.slice(colon + 1);
  if (!afterScheme.startsWith('//')) return false;
  const rest = afterScheme.slice(2);
  const end = rest.search(/[/?#]/);
  const authority = end < 0 ? rest : rest.slice(0, end);
  const at = authority.lastIndexOf('@');
  const hostPort = at < 0 ? authority : authority.slice(at + 1);
  const opener = /^(?:\[|%5[Bb])/.exec(hostPort);
  if (!opener || opener[0] !== '[') return false;
  const closer = /\]|%5[Dd]/.exec(hostPort.slice(opener[0].length));
  return closer !== null && closer[0] === ']';
}

// Carry that one bit from the parsed destination to the href consumer.
// `node.url` (or, for a reference, the url of the definition it names) is the
// destination mdast still holds; by the time `urlTransform` runs, hast has
// spelled it and the answer is gone. Inline links, autolinks, reference links
// and image destinations all pass through here — the component turns an image
// this renderer will not fetch into a click-through link of its own, so an
// image `src` reaches an `href` too. Nothing else about the node is read or
// written, and the mark is consumed by `mentionUrlTransform` rather than
// rendered: `a` and `img` below take the props they name, not a spread.
function remarkLiteralAuthority() {
  return (tree: unknown, file?: { value?: unknown }) => {
    const source = typeof file?.value === 'string' ? file.value : '';
    if (
      source
      && (
        (!source.includes('://') && !source.includes('\\:') && !source.includes('&'))
        || (!source.includes('[') && !source.includes('&'))
      )
    ) {
      return;
    }
    const definitions = new Map<string, string>();
    eachMdastNode(tree as MdastNode, (node) => {
      if (node.type !== 'definition') return;
      if (typeof node.identifier === 'string' && typeof node.url === 'string') {
        definitions.set(node.identifier, node.url);
      }
    });
    eachMdastNode(tree as MdastNode, (node) => {
      let url: string | undefined;
      if (node.type === 'link' || node.type === 'image') {
        if (typeof node.url === 'string') url = node.url;
      } else if (node.type === 'linkReference' || node.type === 'imageReference') {
        if (typeof node.identifier === 'string') url = definitions.get(node.identifier);
      } else {
        return;
      }
      if (url === undefined || !hasLiteralAuthorityBrackets(url)) return;
      const data = (node.data ??= {});
      const properties = (data.hProperties ??= {});
      properties[LITERAL_AUTHORITY] = true;
    });
  };
}

// GFM ends a literal autolink (a bare `https://…` / `www.…`) only at whitespace
// and trims only ASCII trailing punctuation, matching GitHub (remarkjs/remark-gfm#83,
// github/cmark-gfm#377). CJK text puts no space after a URL, so
// `（https://x/pull/1），在等` linked everything up to the next space. CJK script
// and any non-ASCII punctuation, symbol, or space end the URL here, and GFM's
// trailing-punctuation trim runs again on what is left. Only where a literal
// ends changes: explicit `[text](url)` and `<url>` links keep their destination,
// so a URL that really contains CJK can still be written either way.
const AUTOLINK_BOUNDARY =
  /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]|(?!\p{ASCII})[\p{P}\p{S}\p{Z}]/u;
// Where another literal may start inside a swallowed run, by GFM's rule on the
// character before it: `http(s)://` after anything but an ASCII letter, `www.`
// only after punctuation or a symbol (a run holds no whitespace).
const AUTOLINK_START = /(?<![a-z])https?:\/\/|(?<=[\p{P}\p{S}])www\./giu;

type AutolinkNode = {
  type: string;
  value?: string;
  url?: string;
  title?: null;
  children?: AutolinkNode[];
  position?: { start?: { offset?: number } };
};

// GFM's trailing-punctuation rule (mdast-util-gfm-autolink-literal `splitUrl`):
// drop trailing ASCII punctuation, keeping a `)` that closes an open `(`.
function trimAutolinkTrail(url: string): string {
  const trail = /[!"&'),.:;<>?\]}]+$/.exec(url);
  if (!trail) return url;
  let kept = url.slice(0, trail.index);
  let rest = trail[0];
  const opening = kept.split('(').length - 1;
  let closing = kept.split(')').length - 1;
  let close = rest.indexOf(')');
  while (close !== -1 && opening > closing) {
    kept += rest.slice(0, close + 1);
    rest = rest.slice(close + 1);
    close = rest.indexOf(')');
    closing++;
  }
  return kept;
}

// GFM links a literal whose domain's last two labels each hold a letter or digit
// and no underscore, so `http://localhost:3000` links and a bare `https://` does not.
function isAutolinkLiteral(literal: string): boolean {
  const domain = /^[-.\w]*/.exec(literal.replace(/^https?:\/\//i, ''))?.[0] ?? '';
  return domain
    .split('.')
    .slice(-2)
    .every((label) => /[a-z\d]/i.test(label) && !label.includes('_'));
}

// Re-split the run GFM linked as one literal into the links and text it spells
// once a boundary ends each URL, or null to keep GFM's link as it is.
function splitAutolinkRun(run: string): AutolinkNode[] | null {
  if (!AUTOLINK_BOUNDARY.test(run)) return null;
  const nodes: AutolinkNode[] = [];
  let textStart = 0;
  let linkStart = 0;
  for (;;) {
    const tail = run.slice(linkStart);
    const boundary = tail.search(AUTOLINK_BOUNDARY);
    const literal = trimAutolinkTrail(boundary < 0 ? tail : tail.slice(0, boundary));
    let resume = linkStart + 1;
    if (isAutolinkLiteral(literal)) {
      if (linkStart > textStart) nodes.push({ type: 'text', value: run.slice(textStart, linkStart) });
      const url = (/^www\./i.test(literal) ? 'http://' : '') + literal;
      nodes.push({ type: 'link', url, title: null, children: [{ type: 'text', value: literal }] });
      textStart = resume = linkStart + literal.length;
    } else if (linkStart === 0) {
      // The cut left GFM's own literal invalid (a CJK host): keep GFM's link, as
      // this pass only moves where a literal ends and never removes one.
      return null;
    }
    AUTOLINK_START.lastIndex = resume;
    const next = AUTOLINK_START.exec(run);
    if (!next) break;
    linkStart = next.index;
  }
  if (textStart < run.length) nodes.push({ type: 'text', value: run.slice(textStart) });
  return nodes;
}

const NON_ASCII_RE = /\P{ASCII}/u;

function remarkCjkAutolinkBoundary() {
  return (tree: unknown, file: { value?: unknown }) => {
    const source = typeof file.value === 'string' ? file.value : '';
    if (source && (!NON_ASCII_RE.test(source) || !/https?:\/\/|www\./i.test(source))) return;
    const visit = (parent: AutolinkNode) => {
      const children = parent.children;
      if (!children) return;
      for (let index = 0; index < children.length; index++) {
        const node = children[index];
        const label = node.children?.length === 1 ? node.children[0] : undefined;
        const run = label?.type === 'text' ? label.value : undefined;
        const offset = node.position?.start?.offset;
        // A literal autolink: its label is its url (GFM prepends `http://` to
        // `www.`), and it was not written as `[text](url)` or `<url>`.
        const isLiteral = node.type === 'link'
          && run !== undefined
          && (node.url === run || node.url === `http://${run}`)
          && (offset === undefined || (source[offset] !== '[' && source[offset] !== '<'));
        const pieces = isLiteral ? splitAutolinkRun(run) : null;
        if (pieces) {
          children.splice(index, 1, ...pieces);
          index += pieces.length - 1;
        } else {
          visit(node);
        }
      }
    };
    visit(tree as AutolinkNode);
  };
}

// Keep react-markdown's URL sanitizer from stripping our custom schemes (it allows
// only http/https/mailto/tel/relative by default).
function mentionUrlTransform(
  url: string,
  allowLocalFiles: boolean,
  node?: { properties?: Record<string, unknown> },
): string {
  if (
    url.startsWith(`${MENTION_LINK_SCHEME}:`)
    || url.startsWith(`${SECRET_LINK_SCHEME}:`)
    || (allowLocalFiles && isAbsoluteWindowsFileHref(url))
  ) return url;
  const literalAuthority = node?.properties?.[LITERAL_AUTHORITY] === true;
  return defaultUrlTransform(literalAuthority ? repairIpv6Authority(url) : url);
}

// Single tildes (`10~20`) must stay plain text in both chat and letters; two
// tildes (`~~100~~`) still strike out.
const REMARK_GFM: [typeof remarkGfm, { singleTilde: false }] = [remarkGfm, { singleTilde: false }];

// Pre-allocated plugin tuples for all 4 `(softBreaks, annotateCitations)` combinations
// so 300 mounted Markdown bubbles never allocate per-instance plugin arrays.
const REMARK_PLUGINS_BASE = [
  REMARK_GFM,
  remarkCjkFriendly,
  remarkCjkAutolinkBoundary,
  // Unconditional: which destinations were written with a bracketed host is
  // a fact about this text, not about whether it carries citations.
  remarkLiteralAuthority,
  // Unconditional too: a copied reference needs its definition (lib/markdownSource).
  remarkDefinitionSpans,
];
const REMARK_PLUGINS_SOFT_BREAKS = [...REMARK_PLUGINS_BASE, remarkBreaks];
const REMARK_PLUGINS_CITATIONS = [...REMARK_PLUGINS_BASE, remarkCitationSpans];
const REMARK_PLUGINS_SOFT_BREAKS_CITATIONS = [...REMARK_PLUGINS_BASE, remarkBreaks, remarkCitationSpans];

const URL_TRANSFORM_DEFAULT = (url: string, _key: string, node: { properties?: Record<string, unknown> }) =>
  mentionUrlTransform(url, false, node);
const URL_TRANSFORM_LOCAL_FILES = (url: string, _key: string, node: { properties?: Record<string, unknown> }) =>
  mentionUrlTransform(url, true, node);

// Untrusted Markdown (letters between Avibes): a single allowlist-only pipeline
// isolated from every chat power (mentions, `$<NAME>` secret cards, citations,
// local file links, proxy file cards, in-app paths, quoted sentences/passages,
// raw HTML, or any future chat feature added to `Markdown`).
// Bidi/zero-width signs are stripped after parsing by `remarkRevealLetterContent`
// (and again here for defense in depth on URLs), preserving ZWJ/ZWNJ joiners.
function hasBidiOrZeroWidth(value: string): boolean {
  INVISIBLE_SIGN_RE.lastIndex = 0;
  return INVISIBLE_SIGN_RE.test(value);
}

type ParsedUntrustedUrl = ParsedUntrustedLetterUrl;

function parseUntrustedUrl(
  raw: string,
  options: { allowMailto: boolean; literalAuthority?: boolean },
): ParsedUntrustedUrl | null {
  const trimmed = stripInvisibleSigns(raw).trim();
  if (!trimmed) return null;
  const lower = trimmed.toLowerCase();
  const isHttp = lower.startsWith('http://') || lower.startsWith('https://');
  const candidate = isHttp && options.literalAuthority ? repairIpv6Authority(trimmed) : trimmed;
  return parseUntrustedLetterUrl(candidate, { allowMailto: options.allowMailto });
}

function stripTrailingSlash(value: string): string {
  return value.endsWith('/') ? value.slice(0, -1) : value;
}

function hasPlainAsciiHost(raw: string): boolean {
  const afterScheme = raw.replace(/^https?:\/\//i, '');
  const hostPart = afterScheme.split(/[/?#]/, 1)[0];
  return hostPart.length > 0 && !/[^\u0021-\u007e]/.test(hostPart);
}

function isSameVisibleAddress(visibleText: string, parsed: ParsedUntrustedUrl): boolean {
  if (parsed.hasUserinfo || hasBidiOrZeroWidth(visibleText)) return false;
  const trimmed = visibleText.trim();
  if (!trimmed) return false;
  if (parsed.protocol === 'mailto:') {
    return trimmed === parsed.href || trimmed === parsed.href.slice('mailto:'.length);
  }
  const canIgnoreTrailingSlash = !parsed.hasSearchOrHash;
  const normHref = canIgnoreTrailingSlash ? stripTrailingSlash(parsed.href) : parsed.href;
  const normVisible = canIgnoreTrailingSlash ? stripTrailingSlash(trimmed) : trimmed;
  if (normVisible === normHref) return true;
  if (parsed.protocol === 'https:') {
    const withoutHttps = normHref.slice('https://'.length);
    if (normVisible === withoutHttps) return true;
  }
  // Compare normalized URL href (handles non-ASCII paths like `/中文` and `https://a.example?x=1`)
  // ONLY when the written host is plain ASCII so Cyrillic/IDN homographs stay disclosed.
  if (hasPlainAsciiHost(trimmed)) {
    const hasScheme = /^https?:\/\//i.test(trimmed);
    const candidate = hasScheme ? trimmed : parsed.protocol === 'https:' ? `https://${trimmed}` : null;
    if (candidate) {
      try {
        if (new URL(candidate).href === parsed.href) return true;
      } catch {
        // Invalid URL syntax in visible text: keep real address disclosed.
      }
    }
  }
  return false;
}

type HastLikeNode = {
  tagName?: unknown;
  properties?: Record<string, unknown>;
  children?: unknown;
};

function hastHasTag(node: unknown, tagName: string): boolean {
  const el = node as HastLikeNode | undefined;
  if (!el || typeof el !== 'object') return false;
  if (el.tagName === tagName) return true;
  if (!Array.isArray(el.children)) return false;
  return el.children.some((child) => hastHasTag(child, tagName));
}

function extractUntrustedCodeInfo(node: unknown): string {
  const pre = node as HastLikeNode | undefined;
  const code = Array.isArray(pre?.children)
    ? pre.children.find(
        (child): child is HastLikeNode =>
          typeof child === 'object' && child !== null && (child as HastLikeNode).tagName === 'code',
      )
    : undefined;
  const raw = code?.properties?.dataCodeInfo ?? code?.properties?.['data-code-info'];
  return typeof raw === 'string' ? raw.trim() : '';
}

const REMARK_PLUGINS_UNTRUSTED = [
  REMARK_GFM,
  remarkCjkFriendly,
  remarkCjkAutolinkBoundary,
  remarkBreaks,
  remarkLiteralAuthority,
  remarkRevealLetterContent,
];

const REHYPE_PLUGINS_UNTRUSTED: NonNullable<React.ComponentProps<typeof ReactMarkdown>['rehypePlugins']> = [];

const UNTRUSTED_ALLOWED_ELEMENTS: string[] = [
  'p', 'br', 'hr',
  'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'strong', 'em', 'del', 'code', 'pre',
  'blockquote',
  'ul', 'ol', 'li',
  'table', 'thead', 'tbody', 'tr', 'th', 'td',
  'a', 'img', 'input',
];

const URL_TRANSFORM_UNTRUSTED = (url: string, key: string, node: { properties?: Record<string, unknown> }) => {
  const literalAuthority = node?.properties?.[LITERAL_AUTHORITY] === true;
  const parsed = parseUntrustedUrl(url, { allowMailto: key === 'href', literalAuthority });
  return parsed ? parsed.href : '';
};

const UntrustedImage = React.memo<{ src: string; host: string; displayHref: string; alt?: string; title?: string }>(function UntrustedImage({ src, host, displayHref, alt, title }) {
  const { t } = useTranslation();
  const [loaded, setLoaded] = React.useState(false);
  const [failed, setFailed] = React.useState(false);
  const altText = alt?.trim() || null;
  const titleText = title?.trim() || null;

  if (failed) {
    return (
      <span
        data-untrusted-image-failed=""
        data-image-host={host}
        className="my-1.5 inline-flex max-w-full flex-col gap-0.5 rounded-lg border border-border bg-field/60 px-3 py-2 text-xs text-muted"
      >
        <span className="inline-flex items-center gap-1.5">
          <ImageOff aria-hidden="true" className="size-4 shrink-0" />
          <span>{t('contacts.mail.thread.imageLoadFailed')}</span>
        </span>
        <bdi className="min-w-0 break-all font-mono text-[11px]">{displayHref}</bdi>
        {altText ? <bdi className="break-words text-foreground">{altText}</bdi> : null}
        {titleText ? <bdi className="break-words text-muted">{titleText}</bdi> : null}
      </span>
    );
  }
  if (loaded) {
    return (
      <span className="my-1.5 inline-flex max-w-full flex-col gap-1">
        <img
          src={src}
          alt={alt ?? ''}
          referrerPolicy="no-referrer"
          onError={() => setFailed(true)}
          className="block max-w-full rounded-lg"
        />
        {altText ? <bdi className="break-words text-xs text-muted">{altText}</bdi> : null}
        {titleText ? <bdi className="break-words text-xs text-muted">{titleText}</bdi> : null}
      </span>
    );
  }
  return (
    <button
      type="button"
      data-untrusted-image=""
      data-image-host={host}
      onClick={() => setLoaded(true)}
      className="my-1.5 inline-flex max-w-full items-start gap-2 rounded-lg border border-border bg-field/60 px-3 py-2 text-left text-xs text-foreground transition-colors hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <ImageIcon aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-muted" />
      <span className="flex min-w-0 flex-col gap-0.5">
        <span className="font-medium">{t('contacts.mail.thread.imageTapToLoad')}</span>
        {altText ? <bdi className="break-words text-foreground">{altText}</bdi> : null}
        {titleText ? <bdi className="break-words text-muted">{titleText}</bdi> : null}
        <bdi className="min-w-0 break-all font-mono text-[11px] text-muted">{displayHref}</bdi>
      </span>
    </button>
  );
});

const UntrustedImgNode: NonNullable<Components['img']> = function UntrustedImgNodeInner({ src, alt, title, node }) {
  const { t } = useTranslation();
  const hastProps = (node as HastLikeNode | undefined)?.properties;
  const rawTitle = typeof title === 'string' && title
    ? title
    : typeof hastProps?.dataImageTitle === 'string'
      ? hastProps.dataImageTitle
      : typeof hastProps?.['data-image-title'] === 'string'
        ? hastProps['data-image-title']
        : undefined;
  const rawUrlProp = typeof hastProps?.dataRawUrl === 'string'
    ? hastProps.dataRawUrl
    : typeof hastProps?.['data-raw-url'] === 'string'
      ? hastProps['data-raw-url']
      : '';
  const parsed = src ? parseUntrustedUrl(String(src), { allowMailto: false }) : null;
  if (!parsed) {
    const altText = alt?.trim() || null;
    const titleText = rawTitle?.trim() || null;
    const rawSrc = stripInvisibleSigns(src ? String(src) : rawUrlProp).trim();
    if (!altText && !titleText && !rawSrc) return null;
    return (
      <span className="inline-flex flex-wrap gap-1">
        {altText ? <bdi>{altText}</bdi> : null}
        {rawSrc ? (
          <bdi className="break-all font-mono text-xs text-muted">
            {altText ? t('contacts.mail.thread.linkAddress', { url: rawSrc, interpolation: { escapeValue: false } }) : rawSrc}
          </bdi>
        ) : null}
        {titleText ? <bdi>{titleText}</bdi> : null}
      </span>
    );
  }
  return <UntrustedImage src={parsed.href} host={parsed.host} displayHref={parsed.displayHref} alt={alt || undefined} title={rawTitle || undefined} />;
};

const UntrustedAnchorNode: NonNullable<Components['a']> = function UntrustedAnchorNodeInner({ href, children, node }) {
  const { t } = useTranslation();
  const parsed = href ? parseUntrustedUrl(String(href), { allowMailto: true }) : null;
  if (!parsed) {
    const hastProps = (node as HastLikeNode | undefined)?.properties;
    const rawUrlProp = typeof hastProps?.dataRawUrl === 'string'
      ? hastProps.dataRawUrl
      : typeof hastProps?.['data-raw-url'] === 'string'
        ? hastProps['data-raw-url']
        : '';
    const rawUrl = stripInvisibleSigns(rawUrlProp).trim();
    if (!rawUrl || linkText(children).trim() === rawUrl) return <>{children}</>;
    return (
      <>
        {children}
        <bdi data-untrusted-href="" className="ml-1 break-all font-mono text-xs text-muted">
          {t('contacts.mail.thread.linkAddress', { url: rawUrl, interpolation: { escapeValue: false } })}
        </bdi>
      </>
    );
  }
  // Never nest an image's tap-to-load <button> inside an <a>: keep them siblings
  // so tapping to load the image stays valid HTML and never navigates away.
  if (hastHasTag(node, 'img')) {
    return (
      <span className="inline-flex max-w-full flex-wrap items-center gap-1.5">
        {children}
        <a href={parsed.href} target="_blank" rel="noopener noreferrer" data-untrusted-link="">
          <bdi className="break-all font-mono text-xs">{parsed.displayHref}</bdi>
        </a>
      </span>
    );
  }
  const showReal = !isSameVisibleAddress(linkText(children), parsed);
  return (
    <>
      <a href={parsed.href} target="_blank" rel="noopener noreferrer" data-untrusted-link="">
        <bdi>{children}</bdi>
      </a>
      {showReal ? (
        <bdi data-untrusted-href="" className="ml-1 break-all font-mono text-xs text-muted">
          {t('contacts.mail.thread.linkAddress', { url: parsed.displayHref, interpolation: { escapeValue: false } })}
        </bdi>
      ) : null}
    </>
  );
};

const UntrustedTableNode: NonNullable<Components['table']> = ({ children }) => (
  <div className="vr-table-scroll">
    <table>{children}</table>
  </div>
);

const UntrustedPreNode: NonNullable<Components['pre']> = ({ children, node }) => {
  const codeInfo = extractUntrustedCodeInfo(node);
  return (
    <pre className="is-wrapped" data-code-wrap="true">
      {codeInfo ? (
        <div data-code-info="" className="mb-1.5 break-all font-mono text-[11px] text-muted">
          {codeInfo}
        </div>
      ) : null}
      {children}
    </pre>
  );
};

// Every element is marked with the source range it came from, so a selection
// can be copied back as the Markdown that was written (lib/markdownSource).
const rehypePlugins = [rehypeSourceSpans];

// A custom component draws its own element in place of the one react-markdown
// would have, so it carries the marks itself. The wrapper takes no box of its own.
function withSourceSpan<P extends { node?: unknown }>(render: (props: P) => React.ReactNode) {
  return (props: P) => (
    <span className="contents" {...sourceSpanProps(props.node)}>
      {render(props)}
    </span>
  );
}

// Prose-oriented fenced (and untagged) code blocks wrap by default so quoted
// Markdown, AGENTS.md snippets, and plain-text blocks read cleanly without
// horizontal scrolling. Real code languages stay unwrapped with horizontal
// scroll so indentation and column alignment stay intact.
const PROSE_CODE_LANGUAGES = new Set(['', 'text', 'plaintext', 'txt', 'markdown', 'md']);

type HastCodeParent = {
  children?: unknown[];
};

type HastCodeChild = {
  tagName?: unknown;
  properties?: { className?: unknown };
};

function extractCodeBlockLanguage(node: unknown): string {
  const pre = node as HastCodeParent | undefined;
  const code = Array.isArray(pre?.children)
    ? pre.children.find(
        (child): child is HastCodeChild =>
          typeof child === 'object' && child !== null && (child as HastCodeChild).tagName === 'code',
      )
    : undefined;
  const rawClass = code?.properties?.className;
  const classes = Array.isArray(rawClass)
    ? rawClass
    : typeof rawClass === 'string'
      ? rawClass.split(/\s+/)
      : [];
  for (const cls of classes) {
    if (typeof cls === 'string' && cls.startsWith('language-')) {
      return cls.slice('language-'.length).trim().toLowerCase();
    }
  }
  return '';
}

function shouldWrapCodeBlockByDefault(node: unknown): boolean {
  return PROSE_CODE_LANGUAGES.has(extractCodeBlockLanguage(node));
}

// A fenced code block with hover/tap wrap-toggle and copy buttons. The toolbar
// lives on a relatively-positioned wrapper (not the <pre>, which scrolls
// horizontally when unwrapped) so it stays pinned top-right while the code
// scrolls. The code text is read from the rendered <pre> (textContent) rather
// than re-derived from the markdown AST, so CSS wrapping never alters the
// copied text.
const CodeBlock = React.memo<{
  children?: React.ReactNode;
  mdStart?: number;
  mdEnd?: number;
  defaultWrapped: boolean;
}>(function CodeBlock({
  children,
  mdStart,
  mdEnd,
  defaultWrapped,
}) {
  const { t } = useTranslation();
  const preRef = React.useRef<HTMLPreElement>(null);
  const copiedTimerRef = React.useRef<number | null>(null);
  const [copied, setCopied] = React.useState(false);
  const [wrapOverride, setWrapOverride] = React.useState<boolean | null>(null);
  const wrapped = wrapOverride ?? defaultWrapped;
  const wrapModified = wrapOverride !== null && wrapOverride !== defaultWrapped;

  React.useEffect(() => () => {
    if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
  }, []);

  const onToggleWrap = React.useCallback(() => {
    setWrapOverride((prev) => !(prev ?? defaultWrapped));
  }, [defaultWrapped]);

  const onCopy = React.useCallback(async () => {
    const text = preRef.current?.textContent ?? '';
    if (!text) return;
    if (!(await copyTextToClipboard(text))) return;
    setCopied(true);
    if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
    copiedTimerRef.current = window.setTimeout(() => {
      copiedTimerRef.current = null;
      setCopied(false);
    }, 1500);
  }, []);

  const copyLabel = copied ? t('common.copied') : t('common.copy');
  const wrapLabel = t('common.wrapLines');

  return (
    <div
      className="vr-code-block"
      data-md-start={mdStart}
      data-md-end={mdEnd}
      data-wrap-override={wrapModified ? '' : undefined}
    >
      <pre
        ref={preRef}
        className={cn(wrapped && 'is-wrapped')}
        data-code-wrap={wrapped ? 'true' : 'false'}
      >
        {children}
      </pre>
      <div className={cn('vr-code-actions', copied && 'is-copied')}>
        <button
          type="button"
          className={cn('vr-code-action', 'vr-code-wrap', wrapped && 'is-active')}
          onClick={onToggleWrap}
          aria-label={wrapLabel}
          aria-pressed={wrapped}
          title={wrapLabel}
        >
          <WrapText size={14} />
        </button>
        <button
          type="button"
          className={cn('vr-code-action', 'vr-code-copy', copied && 'is-copied')}
          onClick={onCopy}
          aria-label={copyLabel}
          title={copyLabel}
        >
          {copied ? <Check size={14} /> : <Copy size={14} />}
        </button>
      </div>
    </div>
  );
});

const MarkdownImage = React.memo<{
  src?: string;
  alt?: string;
  interactive: boolean;
  localFileWorkdir?: string | null;
  onOpenLocalFile?: (target: LocalFileLinkTarget) => void | Promise<void>;
  findRanges?: FindHighlightRange[];
}>(function MarkdownImage({ src, alt, interactive, localFileWorkdir, onOpenLocalFile, findRanges }) {
  if (!src) return null;

  const url = String(src);
  if (interactive && isProxyMediaUrl(url)) {
    // Pixel dimensions ride on the proxy URL (``?w=&h=``) so the image's
    // box is reserved before it loads — no scroll shift on the transcript.
    const { width, height } = readMediaDims(url);
    return <ChatImage src={url} alt={alt || ''} width={width} height={height} />;
  }

  const label = `🖼 ${alt || url}`;
  const labelNode: React.ReactNode = findRanges && findRanges.length > 0
    ? splitTextByFindRanges(label, findRanges).map((seg, i) =>
        seg.kind === 'plain' ? (
          seg.text
        ) : (
          <mark
            key={i}
            data-chat-find-mark={seg.kind}
            data-chat-find-occ={seg.occ !== undefined ? String(seg.occ) : undefined}
            className={seg.kind === 'active' ? CHAT_FIND_ACTIVE_MARK_CLASS : CHAT_FIND_PASSIVE_MARK_CLASS}
          >
            {seg.text}
          </mark>
        ),
      )
    : label;
  const localFile = interactive && onOpenLocalFile
    ? resolveLocalFileLink(url, localFileWorkdir)
    : null;
  let unlinked: React.ReactNode;
  if (localFile) {
    unlinked = (
      <a
        href={url}
        data-local-file-link="true"
        onClick={(event) => {
          event.preventDefault();
          void onOpenLocalFile?.(localFile);
        }}
        onAuxClick={(event) => event.preventDefault()}
      >
        {labelNode}
      </a>
    );
  } else {
    unlinked = interactive ? (
      <a href={url} target="_blank" rel="noopener noreferrer nofollow">
        {labelNode}
      </a>
    ) : (
      <span>{labelNode}</span>
    );
  }

  // The surrounding Markdown link owns the click. Rendering another anchor
  // here would create invalid nested links and invoke both local-file handlers.
  return <LinkedImageContent linked={<span>{labelNode}</span>} unlinked={unlinked} />;
});

const EMPTY_SESSION_REF_MAP = new Map<string, SessionReference>();
const EMPTY_AGENT_REF_MAP = new Map<string, AgentReference>();
const EMPTY_MAIL_REF_MAP = new Map<string, MailReference>();

type MarkedPassages = NonNullable<ReturnType<typeof markedPassages>>;

type MarkdownRenderContextValue = {
  /** Words of other messages in his own text, each a way to its message. */
  passages?: MarkedPassages;
  onOpenPassage?: (passage: MarkedPassage) => void;
  /** The quotes that can be tapped, by the line they begin on. */
  sentences?: Map<number, QuotedSentence>;
  onOpenSentence?: (sentence: QuotedSentence) => void;
  interactive: boolean;
  secretRequests: boolean;
  binding: CitationBinding | null;
  readOnly: boolean;
  localFileWorkdir?: string | null;
  onOpenLocalFile?: (target: LocalFileLinkTarget) => void | Promise<void>;
  sessionRefMap: Map<string, SessionReference>;
  agentRefMap: Map<string, AgentReference>;
  mailRefMap: Map<string, MailReference>;
};

const DEFAULT_MARKDOWN_RENDER_CONTEXT: MarkdownRenderContextValue = {
  interactive: true,
  secretRequests: false,
  binding: null,
  readOnly: false,
  localFileWorkdir: undefined,
  onOpenLocalFile: undefined,
  sessionRefMap: EMPTY_SESSION_REF_MAP,
  agentRefMap: EMPTY_AGENT_REF_MAP,
  mailRefMap: EMPTY_MAIL_REF_MAP,
};

const MarkdownRenderContext = React.createContext<MarkdownRenderContextValue>(
  DEFAULT_MARKDOWN_RENDER_CONTEXT,
);

// Module-level custom component wrappers read per-render props from
// `MarkdownRenderContext` so ReactMarkdown's `components` map keeps a fixed
// function identity per `interactive` mode and never unmounts/remounts
// `<img>`, `<a>`, or `<CodeBlock>` when metadata props change.
const MarkdownImgNode = withSourceSpan<{ src?: string; alt?: string; node?: unknown }>(
  function MarkdownImgNodeInner({ src, alt, node }) {
    const ctx = React.useContext(MarkdownRenderContext);
    return (
      <MarkdownImage
        src={src ? String(src) : undefined}
        alt={alt || undefined}
        interactive={ctx.interactive}
        localFileWorkdir={ctx.localFileWorkdir}
        onOpenLocalFile={ctx.onOpenLocalFile}
        findRanges={parseFindRangesAttr((node as { properties?: Record<string, unknown> } | undefined)?.properties?.dataFindRanges)}
      />
    );
  },
);

const MarkdownAnchorNode = withSourceSpan<{ href?: string; children?: React.ReactNode; node?: unknown }>(
  function MarkdownAnchorNodeInner({ href, children, node }) {
    const ctx = React.useContext(MarkdownRenderContext);
    const {
      interactive,
      secretRequests,
      binding,
      readOnly,
      localFileWorkdir,
      onOpenLocalFile,
      sessionRefMap,
      agentRefMap,
      mailRefMap,
    } = ctx;
    const url = href ? String(href) : '';
    const mention = parseMentionHref(url);
    if (mention?.target === 'bot') {
      return (
        <BotMentionChip
          handle={mention.value}
          fallback={children}
          interactive={interactive}
        />
      );
    }
    if (mention?.target === 'mail') {
      const ref = mailRefMap.get(mention.value) ?? mailRefMap.get(mention.value.toLowerCase());
      return (
        <MailMentionChip
          address={ref?.address ?? mention.value}
          displayName={ref?.display_name ?? null}
          fallback={children}
        />
      );
    }
    if (mention?.target === 'session') {
      const ref = sessionRefMap.get(mention.value);
      const canOpen = interactive && (ref ? ref.openable !== false : false);
      return (
        <SessionMentionChip
          sessionId={mention.value}
          title={ref ? (ref.title ?? null) : undefined}
          fallback={children}
          interactive={canOpen}
        />
      );
    }
    if (mention?.target === 'agent') {
      const ref = agentRefMap.get(mention.value) ?? agentRefMap.get(normalizeAgentKey(mention.value));
      const canOpen = interactive && (ref ? ref.openable !== false : false);
      return (
        <AgentMentionChip
          name={ref?.name ?? mention.value}
          fallback={children}
          interactive={canOpen}
        />
      );
    }
    if (url.startsWith(`${SECRET_LINK_SCHEME}:`)) {
      const name = url.slice(SECRET_LINK_SCHEME.length + 1);
      return secretRequests ? <SecretRequestCard name={name} readOnly={readOnly} /> : <span>{children}</span>;
    }
    const citation = interactive
      ? findCitation(binding, node, url, linkText(children))
      : null;
    if (citation) return <CitationBadge citation={citation} />;
    if (interactive && url && isProxyMediaUrl(url)) {
      return <FileCard href={url}>{children}</FileCard>;
    }
    const localFile = interactive && onOpenLocalFile
      ? resolveLocalFileLink(url, localFileWorkdir)
      : null;
    if (localFile) {
      return (
        <a
          href={url}
          data-local-file-link="true"
          onClick={(event) => {
            event.preventDefault();
            void onOpenLocalFile?.(localFile);
          }}
          onAuxClick={(event) => event.preventDefault()}
        >
          <LinkedImageProvider>{children}</LinkedImageProvider>
        </a>
      );
    }
    if (!interactive) return <span>{children}</span>;
    const chatPath = inAppChatPath(
      url,
      typeof window === 'undefined' ? null : window.location.href,
    );
    if (chatPath) {
      return (
        <Link to={chatPath}>
          <LinkedImageProvider>{children}</LinkedImageProvider>
        </Link>
      );
    }
    return (
      <a href={url} target="_blank" rel="noopener noreferrer nofollow">
        <LinkedImageProvider>{children}</LinkedImageProvider>
      </a>
    );
  },
);

const MarkdownTableNode: NonNullable<Components['table']> = ({ children, node }) => (
  <div className="vr-table-scroll" {...sourceSpanProps(node)}>
    <table>{children}</table>
  </div>
);

const MarkdownInteractivePreNode: NonNullable<Components['pre']> = ({ children, node }) => {
  const span = sourceSpanProps(node);
  return (
    <CodeBlock
      mdStart={span['data-md-start']}
      mdEnd={span['data-md-end']}
      defaultWrapped={shouldWrapCodeBlockByDefault(node)}
    >
      {children}
    </CodeBlock>
  );
};

const MarkdownStaticPreNode: NonNullable<Components['pre']> = ({ children, node }) => {
  const wrapped = shouldWrapCodeBlockByDefault(node);
  return (
    <pre
      className={cn(wrapped && 'is-wrapped')}
      data-code-wrap={wrapped ? 'true' : 'false'}
      {...sourceSpanProps(node)}
    >
      {children}
    </pre>
  );
};

const MarkdownStaticInputNode: NonNullable<Components['input']> = ({ checked }) => (
  <span aria-hidden="true" data-task-box={checked ? 'checked' : ''}>{checked ? '☑ ' : '☐ '}</span>
);

const UntrustedInputNode: NonNullable<Components['input']> = (props) => (
  <span
    role="checkbox"
    aria-checked={Boolean(props.checked)}
    aria-disabled="true"
  >
    <MarkdownStaticInputNode {...props} />
  </span>
);

// A sentence of a message in this chat goes there on a tap (ui/design: chat/quote). Any other quote is only text.
function MarkdownBlockquoteNode({ node, children }: { node?: unknown; children?: React.ReactNode }) {
  const { sentences, onOpenSentence } = React.useContext(MarkdownRenderContext);
  const line = (node as { position?: { start?: { line?: number } } } | undefined)?.position?.start?.line;
  const sentence = line === undefined ? undefined : sentences?.get(line);
  if (!sentence) return <blockquote {...sourceSpanProps(node)}>{children}</blockquote>;
  const open = () => {
    // Words selected in it are for copying.
    if (window.getSelection()?.isCollapsed !== false) onOpenSentence?.(sentence);
  };
  return (
    <blockquote
      {...sourceSpanProps(node)}
      data-message-quote=""
      role="button"
      tabIndex={0}
      onClick={(event) => {
        // A link or a mention in it keeps its own tap.
        if (event.target instanceof Element && event.target.closest('a, button, [role="button"]') === event.currentTarget) open();
      }}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget || (event.key !== 'Enter' && event.key !== ' ')) return;
        event.preventDefault();
        open();
      }}
      className="vr-quoted-sentence"
    >
      <Quote className="mt-1 size-3 shrink-0" aria-hidden="true" />
      <div className="line-clamp-2 min-w-0 break-words">{children}</div>
    </blockquote>
  );
}

// Words he quoted within his own text go to their message on a tap (ui/design: chat/quote).
function MarkdownPassageNode({ node, children }: { node?: { properties?: Record<string, unknown> }; children?: React.ReactNode }) {
  const { passages, onOpenPassage } = React.useContext(MarkdownRenderContext);
  const passage = passages?.found[Number(node?.properties?.passage)];
  if (!passage || !onOpenPassage) return <>{children}</>;
  const open = () => {
    if (window.getSelection()?.isCollapsed !== false) onOpenPassage(passage);
  };
  return (
    <span
      data-passage=""
      role="button"
      // Over several lines it is drawn in pieces: one stop for the keyboard.
      tabIndex={node?.properties?.first ? 0 : -1}
      onClick={open}
      onKeyDown={(event) => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        event.preventDefault();
        open();
      }}
      className="vr-passage"
    >
      {children}
    </span>
  );
}

const INTERACTIVE_COMPONENTS: Components = {
  ...({ 'quoted-passage': MarkdownPassageNode } as Components),
  blockquote: MarkdownBlockquoteNode,
  img: MarkdownImgNode,
  a: MarkdownAnchorNode,
  table: MarkdownTableNode,
  pre: MarkdownInteractivePreNode,
};

const STATIC_COMPONENTS: Components = {
  img: MarkdownImgNode,
  a: MarkdownAnchorNode,
  table: MarkdownTableNode,
  pre: MarkdownStaticPreNode,
  input: MarkdownStaticInputNode,
};

const UntrustedOlNode: NonNullable<Components['ol']> = ({ children, node, start }) => {
  const hastProps = (node as HastLikeNode | undefined)?.properties;
  const rawDigits = hastProps?.dataOlDigits ?? hastProps?.['data-ol-digits'];
  const digits = typeof rawDigits === 'string' || typeof rawDigits === 'number' ? Number(rawDigits) : 1;
  return (
    <ol
      start={start}
      data-ol-digits={digits > 1 ? String(digits) : undefined}
      style={digits > 1 ? ({ '--vr-ol-indent': `calc(${digits}ch + 1em)` } as React.CSSProperties) : undefined}
    >
      {children}
    </ol>
  );
};

const UNTRUSTED_COMPONENTS: Components = {
  a: UntrustedAnchorNode,
  img: UntrustedImgNode,
  table: UntrustedTableNode,
  pre: UntrustedPreNode,
  ol: UntrustedOlNode,
  input: UntrustedInputNode,
};

// Memoized so stepping `findActiveOccurrence` updates `<mark>` classes in-place
// via `useLayoutEffect` without triggering a full ReactMarkdown AST re-parse.
const MemoReactMarkdown = React.memo(ReactMarkdown);

/**
 * Assign stable React keys to top-level Markdown blocks across content rewrites
 * so unchanged blocks at the START and at the END keep their exact keys and DOM
 * nodes (preserving e.g. a typed SecretRequestCard inside an unchanged end
 * paragraph), while changed middle blocks receive fresh keys.
 */
function reconcileBlockKeys(
  prevKeys: readonly string[],
  prevSigs: readonly string[],
  nextSigs: readonly string[],
  nextIdStart: number,
): { keys: string[]; nextId: number } {
  let prefix = 0;
  while (prefix < prevSigs.length && prefix < nextSigs.length && prevSigs[prefix] === nextSigs[prefix]) {
    prefix += 1;
  }
  let suffix = 0;
  while (
    prevSigs.length - 1 - suffix >= prefix &&
    nextSigs.length - 1 - suffix >= prefix &&
    prevSigs[prevSigs.length - 1 - suffix] === nextSigs[nextSigs.length - 1 - suffix]
  ) {
    suffix += 1;
  }
  let nextId = nextIdStart;
  const keys: string[] = new Array(nextSigs.length);
  for (let i = 0; i < prefix; i += 1) {
    keys[i] = prevKeys[i];
  }
  for (let i = prefix; i < nextSigs.length - suffix; i += 1) {
    keys[i] = `rb-${nextId}`;
    nextId += 1;
  }
  for (let j = 0; j < suffix; j += 1) {
    keys[nextSigs.length - 1 - j] = prevKeys[prevKeys.length - 1 - j];
  }
  return { keys, nextId };
}

function signatureOfReactNode(node: React.ReactNode): string {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return JSON.stringify(String(node));
  if (Array.isArray(node)) {
    const parts: string[] = [];
    let text: string | null = null;
    const flush = () => {
      if (text !== null) parts.push(JSON.stringify(text));
      text = null;
    };
    const visit = (child: React.ReactNode): void => {
      if (child == null || typeof child === 'boolean') return;
      if (typeof child === 'string' || typeof child === 'number') {
        text = (text ?? '') + String(child);
        return;
      }
      if (Array.isArray(child)) {
        child.forEach(visit);
        return;
      }
      if (
        React.isValidElement(child) &&
        child.type === 'mark' &&
        (child.props as Record<string, unknown>)['data-chat-find-mark'] !== undefined
      ) {
        visit((child.props as { children?: React.ReactNode }).children);
        return;
      }
      flush();
      parts.push(signatureOfReactNode(child));
    };
    node.forEach(visit);
    flush();
    return parts.join(',');
  }
  if (React.isValidElement(node)) {
    const props = node.props as Record<string, unknown>;
    // Unwrap find-in-chat `<mark>` wrappers transparently so a rewrite during
    // an active find query still matches unchanged start/end blocks identically.
    if (node.type === 'mark' && props['data-chat-find-mark'] !== undefined) {
      return signatureOfReactNode(props.children as React.ReactNode);
    }
    const typeName =
      typeof node.type === 'string'
        ? node.type
        : (node.type as { displayName?: string; name?: string }).displayName ||
          (node.type as { name?: string }).name ||
          'Component';
    const propParts: string[] = [];
    for (const k of Object.keys(props).sort()) {
      if (
        k === 'children' ||
        k === 'node' ||
        k === 'data-md-start' ||
        k === 'data-md-end' ||
        k === 'data-md-def-start' ||
        k === 'data-md-def-end' ||
        k === 'dataCitationStart' ||
        k === 'dataCitationEnd' ||
        k === 'data-citation-start' ||
        k === 'data-citation-end' ||
        k === 'dataFindRanges' ||
        k === 'data-find-ranges'
      ) {
        continue;
      }
      const v = props[k];
      if (v === undefined || typeof v === 'function') continue;
      propParts.push(`${k}=${typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v)}`);
    }
    return `<${typeName}${propParts.length ? ` ${propParts.join(' ')}` : ''}>${signatureOfReactNode(props.children as React.ReactNode)}</${typeName}>`;
  }
  return '';
}

function extractTopLevelNodes(rendered: React.ReactNode): React.ReactNode[] {
  if (rendered == null || typeof rendered === 'boolean') return [];
  if (!React.isValidElement(rendered)) return [rendered];
  if (rendered.type === React.Fragment) {
    const out: React.ReactNode[] = [];
    const children = (rendered.props as { children?: React.ReactNode }).children;
    React.Children.forEach(children, (child) => {
      if (child != null && typeof child !== 'boolean') out.push(child);
    });
    return out;
  }
  return [rendered];
}

const StableBlocksMarkdown = React.memo(function StableBlocksMarkdown({
  text,
  remarkPlugins,
  rehypePlugins: plugins,
  components,
  urlTransform,
  keysRef,
}: {
  text: string;
  remarkPlugins: React.ComponentProps<typeof ReactMarkdown>['remarkPlugins'];
  rehypePlugins: React.ComponentProps<typeof ReactMarkdown>['rehypePlugins'];
  components: Components;
  urlTransform: NonNullable<React.ComponentProps<typeof ReactMarkdown>['urlTransform']>;
  keysRef: React.MutableRefObject<readonly string[] | null>;
}) {
  const nodes = React.useMemo(() => {
    const rendered = ReactMarkdown({
      remarkPlugins,
      rehypePlugins: plugins,
      components,
      urlTransform,
      children: text,
    });
    return extractTopLevelNodes(rendered);
  }, [remarkPlugins, plugins, components, urlTransform, text]);

  const elements = React.useMemo(
    () => nodes.filter((node): node is React.ReactElement => React.isValidElement(node)),
    [nodes],
  );

  // First render assigns positional keys with ZERO tree-signature work (most
  // Bot messages are never rewritten). Signatures are computed lazily ONLY when
  // `text` itself changes — never when find-in-chat highlights toggle `<mark>`
  // nodes inside the same content.
  const [blockState, setBlockState] = React.useState<{
    text: string;
    elements: readonly React.ReactElement[];
    sigs: readonly string[] | null;
    keys: readonly string[];
    nextId: number;
  }>(() => ({
    text,
    elements,
    sigs: null,
    keys: elements.map((_, i) => `rb-${i}`),
    nextId: elements.length,
  }));

  let activeKeys = blockState.keys;
  if (blockState.text !== text) {
    const prevSigs = blockState.sigs ?? blockState.elements.map(signatureOfReactNode);
    const nextSigs = elements.map(signatureOfReactNode);
    const next = reconcileBlockKeys(blockState.keys, prevSigs, nextSigs, blockState.nextId);
    setBlockState({
      text,
      elements,
      sigs: nextSigs,
      keys: next.keys,
      nextId: next.nextId,
    });
    activeKeys = next.keys;
  }

  // Publish active block keys to parent Markdown before its layout effect stamps
  // `data-rev-block-key` on each direct child of `.vr-markdown` (after `sourceRef`
  // attaches `rootElRef` and before `ChatTranscript`'s `afterCommit` runs).
  React.useLayoutEffect(() => {
    keysRef.current = activeKeys;
  }, [activeKeys, keysRef]);

  const keyedNodes: React.ReactNode[] = [];
  let elementIndex = 0;
  for (const node of nodes) {
    if (React.isValidElement(node)) {
      keyedNodes.push(
        React.cloneElement(node, {
          key: activeKeys[elementIndex] ?? `rb-fallback-${elementIndex}`,
        }),
      );
      elementIndex += 1;
    } else {
      keyedNodes.push(node);
    }
  }
  return <>{keyedNodes}</>;
});

export type MarkdownProps = {
  content: string;
  className?: string;
  interactive?: boolean;
  softBreaks?: boolean;
  /** Mention sidecar — when present, `@<name>` / `#<id>` markers in `content`
   *  render as inline chips (see lib/mentions). */
  references?: MentionReference[];
  /** Opt-in for Agent-authored replies: resolve `#<session-id>`, bare `#ses...`,
   *  and `@<bot:handle>` only against resolved `references` (and live Bots),
   *  leaving unresolved ids as exact plain text without broken chips. */
  agentMentions?: boolean;
  /** Opt-in: render `$<NAME>` dynamic-ask markers as interactive SecretRequestCards. ONLY the
   *  agent-reply surface sets this — user bubbles, previews, and docs must NOT, or user-authored
   *  or quoted text could mint an "agent asked for this secret" card that creates a vault
   *  secret on click. */
  secretRequests?: boolean;
  /** Citation binding — the sidecar already read against the exact text this
   *  renderer is handed (`bindCitations`, then `remapCitations` through whatever
   *  the caller cut out of the stored row). The links it names render as compact
   *  numbered source badges instead of bare domain links; everything else stays
   *  an ordinary link. ONLY the agent-reply surface passes one: the badge is an
   *  attribution claim, so a user bubble or a quoted preview must not be able to
   *  mint one. The text already reads correctly without it. */
  citations?: CitationBinding | null;
  /** Agent-reply opt-in: `/abs/path` and `./relative/path` Markdown links open
   *  in Avibe's Editor. Relative paths resolve from the owning Session workdir. */
  localFileWorkdir?: string | null;
  onOpenLocalFile?: (target: LocalFileLinkTarget) => void | Promise<void>;
  /** The surface can never accept another write (an archived session's transcript).
   *  Narrow by design: it locks the interactive markers this renderer can mint —
   *  today the secret-request cards — and deliberately does NOT touch reads
   *  (images, file cards, links), which stay fully usable on a read-only
   *  transcript. Ignored unless `secretRequests` is on. */
  readOnly?: boolean;
  /** Active in-conversation Find query to highlight inline with `<mark>` elements. */
  findQuery?: string;
  /** Zero-based match index inside this message to emphasize as the current match. */
  findActiveOccurrence?: number | null;
  /** Opt-in for revise-latest Bot rows: preserve stable keys and DOM nodes for unchanged
   *  start/end top-level blocks across rewrites and tag each with `data-rev-block-key`. */
  stableBlocks?: boolean;
  /** Which `> ` lines are words of a message in this chat (`MessageQuote.sentences`), and what a tap on one does. */
  sentences?: readonly QuotedSentence[];
  onOpenSentence?: (sentence: QuotedSentence) => void;
  /** Render text written outside this chat (letters): ONE allowlist-only switch
   *  that turns off every chat power (mentions, secret cards, citations, local
   *  file links, proxy file cards, in-app paths, quoted sentences/passages, raw
   *  HTML, and any future chat feature), restricts links to absolute
   *  http/https/mailto with real-address disclosure, and never auto-fetches
   *  images (tap to load, no referrer). */
  untrusted?: boolean;
  /** Which marked words of his own text come from a message (`markedPassages`), and what a tap on them does. */
  passages?: MarkedPassages;
  onOpenPassage?: (passage: MarkedPassage) => void;
};

const EMPTY_PASSES: readonly (readonly TextEdit[])[] = [];
const PLAIN_BLOCK_KEYS: readonly string[] = ['plain'];

const PlainMarkdown = React.memo(function PlainMarkdown({
  content,
  findQuery,
}: {
  content: string;
  findQuery: string;
}) {
  const body = React.useMemo(() => {
    if (!findQuery) return content;
    let occ = 0;
    return splitTextForFind(content, findQuery, null).map((seg, idx) =>
      seg.kind === 'plain' ? (
        seg.text
      ) : (
        <mark
          key={idx}
          data-chat-find-mark="match"
          data-chat-find-occ={String(occ++)}
          className={CHAT_FIND_PASSIVE_MARK_CLASS}
        >
          {seg.text}
        </mark>
      ),
    );
  }, [content, findQuery]);

  return (
    <div className="vr-markdown-plain" data-md-start={0} data-md-end={content.length}>
      {body}
    </div>
  );
});

class MarkdownRenderBoundary extends React.Component<
  { resetKey: string; content: string; findQuery: string; children: React.ReactNode },
  { failed: boolean; key: string }
> {
  state = { failed: false, key: this.props.resetKey };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  static getDerivedStateFromProps(
    props: { resetKey: string },
    state: { failed: boolean; key: string },
  ) {
    if (props.resetKey !== state.key) {
      return { failed: false, key: props.resetKey };
    }
    return null;
  }

  render() {
    if (this.state.failed) {
      return <PlainMarkdown content={this.props.content} findQuery={this.props.findQuery} />;
    }
    return this.props.children;
  }
}

const UntrustedMarkdown = React.memo(function UntrustedMarkdown({
  content,
  className,
}: {
  content: string;
  className?: string;
}) {
  const reading = React.useMemo(() => readLetter(content), [content]);
  if (reading.mode === 'plain') {
    return (
      <div
        data-untrusted-markdown=""
        data-untrusted-plain={reading.reason}
        className={cn('vr-markdown min-w-0 max-w-full whitespace-pre-wrap break-words', className)}
      >
        <bdi>{reading.text}</bdi>
      </div>
    );
  }
  return (
    <div data-untrusted-markdown="" className={cn('vr-markdown min-w-0 max-w-full', className)}>
      <MarkdownRenderBoundary resetKey={content} content={stripInvisibleSigns(content)} findQuery="">
        <MemoReactMarkdown
          remarkPlugins={REMARK_PLUGINS_UNTRUSTED}
          rehypePlugins={REHYPE_PLUGINS_UNTRUSTED}
          allowedElements={UNTRUSTED_ALLOWED_ELEMENTS}
          components={UNTRUSTED_COMPONENTS}
          urlTransform={URL_TRANSFORM_UNTRUSTED}
        >
          {content}
        </MemoReactMarkdown>
      </MarkdownRenderBoundary>
    </div>
  );
});

const TrustedMarkdown = React.memo(function TrustedMarkdown({
  content,
  className,
  interactive = true,
  softBreaks = false,
  references,
  agentMentions = false,
  secretRequests = false,
  citations,
  localFileWorkdir,
  onOpenLocalFile,
  readOnly = false,
  findQuery,
  findActiveOccurrence = null,
  stableBlocks = false,
  sentences,
  onOpenSentence,
  passages,
  onOpenPassage,
}: Omit<MarkdownProps, 'untrusted'>) {
  const sessionRefMap = React.useMemo(() => {
    if (!references?.length) return EMPTY_SESSION_REF_MAP;
    const map = new Map<string, SessionReference>();
    for (const ref of references) {
      if (ref.kind === 'session') map.set(ref.session_id, ref);
    }
    return map.size > 0 ? map : EMPTY_SESSION_REF_MAP;
  }, [references]);
  const agentRefMap = React.useMemo(() => {
    if (!references?.length) return EMPTY_AGENT_REF_MAP;
    const map = new Map<string, AgentReference>();
    for (const ref of references) {
      if (ref.kind === 'agent') {
        map.set(ref.name, ref);
        const norm = normalizeAgentKey(ref.name);
        if (norm && !map.has(norm)) map.set(norm, ref);
      }
    }
    return map.size > 0 ? map : EMPTY_AGENT_REF_MAP;
  }, [references]);
  const mailRefMap = React.useMemo(() => {
    if (!references?.length) return EMPTY_MAIL_REF_MAP;
    const map = new Map<string, MailReference>();
    for (const ref of references) {
      if (ref.kind === 'mail') {
        map.set(ref.address, ref);
        map.set(ref.address.toLowerCase(), ref);
      }
    }
    return map.size > 0 ? map : EMPTY_MAIL_REF_MAP;
  }, [references]);
  const plain = React.useMemo(() => shouldShowPlainMarkdown(content), [content]);
  const prepared = React.useMemo(() => {
    if (plain) {
      return { text: content, binding: null, passes: EMPTY_PASSES, quoted: undefined };
    }
    let text = content;
    let binding = citations ?? null;
    const passes: TextEdit[][] = [];
    let quoted: Map<number, QuotedSentence> | undefined;
    if (sentences?.length) {
      const pass = closeQuotes(text, sentences);
      text = pass.text;
      quoted = pass.at;
      binding = remapCitations(binding, pass.edits);
      passes.push(pass.edits);
    }
    // Run secret-request detection BEFORE mention rewriting so user-editable
    // Session or Bot titles (e.g. a Session titled `$<API_KEY>`) inserted by
    // `linkifyMentions` can never manufacture a SecretRequestCard.
    if (secretRequests) {
      const pass = linkifySecretRequests(text);
      text = pass.text;
      binding = remapCitations(binding, pass.edits);
      passes.push(pass.edits);
    }
    const useAgentMentions = agentMentions || (!(references && references.length) && text.includes('#<top'));
    if (useAgentMentions || (references && references.length)) {
      const pass = linkifyMentions(
        text,
        references,
        useAgentMentions ? { agentReply: true } : undefined,
      );
      text = pass.text;
      binding = remapCitations(binding, pass.edits);
      passes.push(pass.edits);
    }
    return { text, binding, passes, quoted };
  }, [plain, content, references, agentMentions, secretRequests, citations, sentences]);
  const rootElRef = React.useRef<HTMLDivElement | null>(null);
  const stableBlockKeysRef = React.useRef<readonly string[] | null>(null);
  const activeMarksRef = React.useRef<HTMLElement[]>([]);
  const sourceRef = React.useCallback(
    (root: HTMLDivElement | null) => {
      rootElRef.current = root;
      if (root) bindMarkdownSource(root, { content, text: prepared.text, passes: prepared.passes });
    },
    [content, prepared],
  );

  // The citation annotation is only ever read back on the surface that renders
  // badges, so the walk that writes it is attached only there — every other
  // markdown surface parses exactly what it parsed before. A legacy row needs no
  // annotation: it is matched on the link's own spelling, not on where it sits.
  const annotateCitations = interactive && !!prepared.binding?.bound.length;

  const remarkPlugins = softBreaks
    ? (annotateCitations ? REMARK_PLUGINS_SOFT_BREAKS_CITATIONS : REMARK_PLUGINS_SOFT_BREAKS)
    : (annotateCitations ? REMARK_PLUGINS_CITATIONS : REMARK_PLUGINS_BASE);

  const renderContextValue = React.useMemo<MarkdownRenderContextValue>(
    () =>
      interactive &&
      !secretRequests &&
      !prepared.quoted &&
      !passages &&
      !prepared.binding &&
      !readOnly &&
      localFileWorkdir === undefined &&
      onOpenLocalFile === undefined &&
      sessionRefMap === EMPTY_SESSION_REF_MAP &&
      agentRefMap === EMPTY_AGENT_REF_MAP &&
      mailRefMap === EMPTY_MAIL_REF_MAP
        ? DEFAULT_MARKDOWN_RENDER_CONTEXT
        : {
            interactive,
            sentences: prepared.quoted,
            onOpenSentence,
            passages,
            onOpenPassage,
            secretRequests,
            binding: prepared.binding,
            readOnly,
            localFileWorkdir,
            onOpenLocalFile,
            sessionRefMap,
            agentRefMap,
            mailRefMap,
          },
    [interactive, prepared.quoted, onOpenSentence, passages, onOpenPassage, secretRequests, prepared.binding, readOnly, localFileWorkdir, onOpenLocalFile, sessionRefMap, agentRefMap, mailRefMap],
  );
  const components = interactive ? INTERACTIVE_COMPONENTS : STATIC_COMPONENTS;

  // Decouple `findActiveOccurrence` from `effectiveRehypePlugins`: emit
  // `data-chat-find-occ` on every `<mark>` once per `findQuery`, and toggle
  // the active class in-place via `useLayoutEffect` so Next/Prev does zero
  // Markdown AST re-parses.
  const trimmedFindQuery = findQuery?.trim() ?? '';
  const activeFindQuery = trimmedFindQuery ? findQuery! : '';
  const effectiveRehypePlugins = React.useMemo(
    () =>
      trimmedFindQuery || (interactive && passages)
        ? [
            ...rehypePlugins,
            ...(interactive && passages ? [rehypePassages(passages)] : []),
            ...(trimmedFindQuery ? [rehypeFindHighlights(findQuery!, null, interactive ? prepared.binding : null)] : []),
          ]
        : rehypePlugins,
    [trimmedFindQuery, findQuery, interactive, prepared.binding, passages],
  );

  const urlTransform = onOpenLocalFile ? URL_TRANSFORM_LOCAL_FILES : URL_TRANSFORM_DEFAULT;

  React.useLayoutEffect(() => {
    for (const prev of activeMarksRef.current) {
      if (prev.isConnected) {
        prev.setAttribute('data-chat-find-mark', 'match');
        prev.className = CHAT_FIND_PASSIVE_MARK_CLASS;
      }
    }
    activeMarksRef.current = [];
    const root = rootElRef.current;
    if (!root || !trimmedFindQuery || findActiveOccurrence === null) return;
    const nextActive = Array.from(
      root.querySelectorAll<HTMLElement>(`mark[data-chat-find-occ="${findActiveOccurrence}"]`),
    );
    for (const mark of nextActive) {
      mark.setAttribute('data-chat-find-mark', 'active');
      mark.className = CHAT_FIND_ACTIVE_MARK_CLASS;
    }
    activeMarksRef.current = nextActive;
  }, [findActiveOccurrence, activeFindQuery, plain, remarkPlugins, effectiveRehypePlugins, urlTransform, prepared.text, renderContextValue]);

  React.useLayoutEffect(() => {
    if (!stableBlocks) return;
    const root = rootElRef.current;
    const keys = plain ? PLAIN_BLOCK_KEYS : stableBlockKeysRef.current;
    if (!root || !keys) return;
    const children = root.children;
    for (let i = 0; i < children.length && i < keys.length; i += 1) {
      const child = children[i];
      if (child instanceof HTMLElement) {
        child.dataset.revBlockKey = keys[i];
      }
    }
  }, [stableBlocks, plain, prepared.text, effectiveRehypePlugins]);

  return (
    <div ref={sourceRef} className={cn('vr-markdown', className)}>
      {plain ? (
        <PlainMarkdown content={content} findQuery={activeFindQuery} />
      ) : (
        <MarkdownRenderBoundary resetKey={prepared.text} content={content} findQuery={activeFindQuery}>
          <MarkdownRenderContext.Provider value={renderContextValue}>
            {stableBlocks ? (
              <StableBlocksMarkdown
                text={prepared.text}
                remarkPlugins={remarkPlugins}
                rehypePlugins={effectiveRehypePlugins}
                components={components}
                urlTransform={urlTransform}
                keysRef={stableBlockKeysRef}
              />
            ) : (
              <MemoReactMarkdown
                remarkPlugins={remarkPlugins}
                rehypePlugins={effectiveRehypePlugins}
                components={components}
                urlTransform={urlTransform}
              >
                {prepared.text}
              </MemoReactMarkdown>
            )}
          </MarkdownRenderContext.Provider>
        </MarkdownRenderBoundary>
      )}
    </div>
  );
});

export const Markdown = React.memo(function Markdown(props: MarkdownProps) {
  if (props.untrusted) {
    return <UntrustedMarkdown content={props.content} className={props.className} />;
  }
  const { untrusted: _ignored, ...rest } = props;
  return <TrustedMarkdown {...rest} />;
});
