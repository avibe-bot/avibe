import {
  forwardRef,
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
  type Ref,
} from 'react';
import { LexicalComposer } from '@lexical/react/LexicalComposer';
import { PlainTextPlugin } from '@lexical/react/LexicalPlainTextPlugin';
import { ContentEditable } from '@lexical/react/LexicalContentEditable';
import { LexicalErrorBoundary } from '@lexical/react/LexicalErrorBoundary';
import { OnChangePlugin } from '@lexical/react/LexicalOnChangePlugin';
import { HistoryPlugin } from '@lexical/react/LexicalHistoryPlugin';
import { useLexicalComposerContext } from '@lexical/react/LexicalComposerContext';
import {
  $addUpdateTag,
  $createParagraphNode,
  $createRangeSelection,
  $createTextNode,
  $getRoot,
  $getSelection,
  $isElementNode,
  $isLineBreakNode,
  $isNodeSelection,
  $isRangeSelection,
  $isTextNode,
  $setSelection,
  COMMAND_PRIORITY_HIGH,
  HISTORIC_TAG,
  HISTORY_PUSH_TAG,
  KEY_ENTER_COMMAND,
  PASTE_COMMAND,
  ParagraphNode,
  SKIP_SCROLL_INTO_VIEW_TAG,
  TextNode,
  type EditorState,
  type LexicalNode,
  type PointType,
} from 'lexical';
import {
  BeautifulMentionsPlugin,
  BeautifulMentionNode,
  $isBeautifulMentionNode,
  createBeautifulMentionNode,
  useBeautifulMentions,
  type BeautifulMentionComponentProps,
  type BeautifulMentionsItem,
  type BeautifulMentionsMenuProps,
  type BeautifulMentionsMenuItemProps,
} from 'lexical-beautiful-mentions';

import { useTranslation } from 'react-i18next';

import { filesFromClipboard } from '../../lib/clipboardFiles';
import { isKeyboardCarried, isSoftKeyboardOpen, isTouchCapableDevice } from '../../lib/softKeyboard';
import { cn } from '../../lib/utils';
import { dedupeReferences, type MentionReference } from '../../lib/mentions';
import type { BotAvatar as BotAvatarSpec } from '../../lib/bots';
import { useBots } from '../../context/BotsContext';
import { BotAvatar } from '../ui/bot-avatar';
import { BackendAvatar } from '../visual';
import { monogramInitial } from './contacts/friendsModel';
import { TopicFace } from './topics/TopicFace';
import type { BackendId } from '../../lib/agentBackends';
import {
  applyVoiceInsertionWithSnapshot,
  voiceInsertionSnapshot,
  type VoiceInsertionSnapshot,
} from '../../lib/voiceCleanup';
import { isComposingKey } from '@/lib/imeComposition';
import { useLatestRef } from '@/lib/useLatestRef';

export type AgentSearchResult = {
  kind?: 'agent';
  name: string;
  agent_id?: string | null;
  backend?: string | null;
  description?: string | null;
};
/** A Bot in the `@` list (docs/plans/bots.md D3): it leads the list, with its avatar. */
export type BotSearchResult = {
  kind: 'bot';
  handle: string;
  display_name: string;
  avatar: BotAvatarSpec | null;
};
/** A Contact in the `@` list of partner chats: friends, partners of his other Avibes, and ordinary addresses. */
export type MailSearchResult = {
  kind: 'mail';
  address: string;
  display_name: string;
  has_name?: boolean;
};
export type MentionSearchResult = AgentSearchResult | BotSearchResult | MailSearchResult;
export type SessionSearchResult = {
  session_id: string;
  title?: string | null;
  partner?: string | null;
  agent_backend?: string | null;
};

export interface MentionEditorHandle {
  focus: () => void;
  /** Empty the editor. ``blur``: the editor is giving up focus (the soft
   *  keyboard closes after a send), so no selection is put back: writing one to
   *  the DOM would focus the editor again. */
  clear: (options?: { blur?: boolean }) => void;
  /** Append free text at the end (voice transcript) without disturbing chips,
   *  after ``separator`` (a space by default) when the editor is non-empty. */
  append: (text: string, separator?: string) => void;
  /** Synchronously insert text carried across a new-topic hand-over at the end,
   *  preserving newlines and leaving the caret behind it. */
  insertCarriedText: (text: string) => void;
  /** Capture the serialized draft and logical selection before a toolbar click
   *  moves DOM focus away from the editor. */
  captureSelection: () => VoiceInsertionSnapshot;
  /** Replace a captured logical range while preserving untouched mention chips.
   *  Returns false if the draft changed or the range can no longer be mapped. */
  replaceSelection: (snapshot: VoiceInsertionSnapshot, text: string) => boolean;
  /** Render a transient voice preview inside the captured range. Successive
   *  previews replace one another without persisting as draft edits. */
  showVoicePreview: (snapshot: VoiceInsertionSnapshot, text: string) => boolean;
  /** Replace the active preview, or the original captured range, with the final
   *  cleaned transcript as one ordinary draft edit. Returns the committed
   *  insertion so callers can preserve the caret at its end. */
  commitVoicePreview: (
    snapshot: VoiceInsertionSnapshot,
    text: string,
  ) => VoiceInsertionSnapshot | null;
  /** Restore the rich editor state captured before the first voice preview.
   *  Refuses to restore if the user has changed the draft since that preview. */
  restoreVoicePreview: () => boolean;
  /** Replace the whole editor with plain text (restore on a failed send).
   *  ``focus: false``: leave it unfocused, with no selection, so a closed soft
   *  keyboard stays closed until the user taps the field. */
  setText: (text: string, options?: { focus?: boolean }) => void;
  /** Replace the whole editor with a saved draft read again after mount. It is
   *  reported like the mount-time seed (``isDraftSeed``), not as a user edit. */
  seedText: (text: string) => void;
  /** Insert a mention chip at the current cursor — same node a picker-selected
   *  `@`/`#` yields — when triggered from outside the editor (e.g. "reference
   *  this session" in the sidebar). */
  insertMention: (
    trigger: string,
    value: string,
    data?: Record<string, string | number | boolean | null>,
  ) => void;
}

export interface MentionEditorProps {
  placeholder?: string;
  disabled?: boolean;
  autoFocus?: boolean;
  /** Seed once (saved draft). Markers in the seed restore as plain text in v1. */
  initialText?: string | null;
  className?: string;
  /** ``isDraftSeed`` flags the change produced by the mount-time draft seed
   *  (BootstrapPlugin), so callers can mirror the value without treating the
   *  restore as a user edit (e.g. skip re-persisting it as a draft).
   *  ``isProgrammaticClear`` flags ``clear()`` so callers that already recorded
   *  the optimistic empty draft do not re-arm autosave when Lexical flushes. */
  onChange: (
    text: string,
    references: MentionReference[],
    isDraftSeed?: boolean,
    isVoicePreview?: boolean,
    isProgrammaticClear?: boolean,
  ) => void;
  onSubmit: () => void;
  /** The `@` list: Bots first, then Agents. */
  onSearchAgents: (query: string) => Promise<MentionSearchResult[]>;
  onSearchSessions: (query: string) => Promise<SessionSearchResult[]>;
  /** Pasting a file into the editor (clipboard screenshot or OS-copied file)
   *  hands it here instead of pasting as text. Unset → paste behaves as plain
   *  text (e.g. when the composer has no upload target). */
  onPasteFiles?: (files: File[]) => void;
  /** Fires once when the editor is mounted and seeded so a carried keyboard can take over. */
  onReady?: () => void;
}

// Per-trigger chip classes — styled in index.css to read like a Badge
// (success/mint for agents, info/cyan for sessions).
// Chip styling for the mention nodes inside the editor — Tailwind utilities that
// mirror Badge's success (agent) / info (session) variants.
const MENTION_THEME = {
  '@': 'rounded-full border border-mint/40 bg-mint-soft px-1.5 py-px font-medium text-mint-ink',
  '@Focused': 'ring-1 ring-mint/60',
  '#': 'rounded-full border border-cyan/40 bg-cyan-soft px-1.5 py-px font-medium text-cyan-ink',
  '#Focused': 'ring-1 ring-cyan/60',
};

// Walk a Lexical node into our marker text, collecting references as it goes.
function nodeToMarkerText(node: LexicalNode, refs: MentionReference[]): string {
  if ($isBeautifulMentionNode(node)) {
    const trigger = node.getTrigger();
    const value = node.getValue();
    const data = (node.getData() ?? {}) as Record<string, string | number | boolean | null>;
    if (trigger === '@') {
      // The kind decides the meaning (D3): a Bot's chip shows its display name
      // but its marker carries the frozen handle, so a rename never alters it.
      if (data.kind === 'bot' && typeof data.handle === 'string' && data.handle) {
        refs.push({ kind: 'bot', handle: data.handle, display_name: value });
        return `@<bot:${data.handle}>`;
      }
      if (data.kind === 'mail' && typeof data.address === 'string' && data.address && !/[>\s]/.test(data.address)) {
        const hasName = data.hasName !== false && value !== data.address;
        refs.push({
          kind: 'mail',
          address: data.address,
          ...(hasName ? { display_name: value } : {}),
        });
        return `@<mail:${data.address}>`;
      }
      // The marker terminates at the first `>`; a name containing `>` (or a
      // newline) would serialize to an ambiguous `@<a>b>`. Such names can't be
      // round-tripped, so fall back to plain text rather than a broken marker.
      // (searchAgents also filters these out — this is defense in depth.)
      if (/[>\n]/.test(value)) return `@${value}`;
      refs.push({
        kind: 'agent',
        name: value,
        agent_id: data.agentId != null ? String(data.agentId) : undefined,
        backend: data.backend != null ? String(data.backend) : undefined,
      });
      return `@<agent:${value}>`;
    }
    if (trigger === '#') {
      const sessionId = data.sessionId != null ? String(data.sessionId) : value;
      refs.push({
        kind: 'session',
        session_id: sessionId,
        title: data.untitled === true ? null : value,
      });
      return `#<${sessionId}>`;
    }
    return `${trigger}${value}`;
  }
  if ($isLineBreakNode(node)) return '\n';
  if ($isTextNode(node)) return node.getTextContent();
  if ($isElementNode(node)) {
    return node
      .getChildren()
      .map((child) => nodeToMarkerText(child, refs))
      .join('');
  }
  return '';
}

function serializeEditorState(state: EditorState): { text: string; references: MentionReference[] } {
  return state.read(serializeCurrentEditor);
}

function serializeCurrentEditor(): { text: string; references: MentionReference[] } {
  const refs: MentionReference[] = [];
  const blocks = $getRoot()
    .getChildren()
    .map((block) => nodeToMarkerText(block, refs));
  return { text: blocks.join('\n'), references: dedupeReferences(refs) };
}

const serializedNodeLength = (node: LexicalNode): number => nodeToMarkerText(node, []).length;

// Mention markers and their visible chip titles use different coordinate
// systems. Keep leaf ranges in marker offsets and use visible text only when a
// captured boundary touches a mention chip.
type SerializedVisibleSegment = {
  start: number;
  end: number;
  visibleText: string;
  mention: boolean;
};

function serializedVisibleSegments(): SerializedVisibleSegment[] {
  const segments: SerializedVisibleSegment[] = [];
  const visit = (node: LexicalNode, base: number, rootLevel = false) => {
    if ($isBeautifulMentionNode(node) || $isLineBreakNode(node) || $isTextNode(node)) {
      const visibleText = $isBeautifulMentionNode(node)
        ? node.getValue()
        : node.getTextContent();
      segments.push({
        start: base,
        end: base + serializedNodeLength(node),
        visibleText,
        mention: $isBeautifulMentionNode(node),
      });
      return;
    }
    if (!$isElementNode(node)) return;
    let offset = base;
    const children = node.getChildren();
    for (let index = 0; index < children.length; index += 1) {
      visit(children[index], offset);
      offset += serializedNodeLength(children[index]);
      if (rootLevel && index < children.length - 1) {
        segments.push({ start: offset, end: offset + 1, visibleText: '\n', mention: false });
        offset += 1;
      }
    }
  };
  visit($getRoot(), 0, true);
  return segments;
}

function visibleBoundaryAtOffset(target: number, side: 'left' | 'right'): string | undefined {
  const segments = serializedVisibleSegments();
  const ordered = side === 'left' ? [...segments].reverse() : segments;
  for (const segment of ordered) {
    if (side === 'left' && target <= segment.start) continue;
    if (side === 'right' && target >= segment.end) continue;
    if (!segment.mention) return undefined;
    if (segment.end - segment.start === segment.visibleText.length) {
      const offset = Math.max(0, Math.min(target - segment.start, segment.visibleText.length));
      return side === 'left'
        ? (Array.from(segment.visibleText.slice(0, offset)).at(-1) ?? '')
        : (Array.from(segment.visibleText.slice(offset))[0] ?? '');
    }
    const characters = Array.from(segment.visibleText);
    return side === 'left' ? (characters.at(-1) ?? '') : (characters[0] ?? '');
  }
  return undefined;
}

type SerializedPoint = {
  key: string;
  offset: number;
  type: 'text' | 'element';
};

function serializedOffsetForPoint(point: PointType): number | null {
  const root = $getRoot();
  const visit = (node: LexicalNode, base: number, rootLevel = false): number | null => {
    if (node.getKey() === point.key) {
      if (point.type === 'text' && $isTextNode(node)) {
        const serialized = nodeToMarkerText(node, []);
        if ($isBeautifulMentionNode(node)) {
          return base + (point.offset === 0 ? 0 : serialized.length);
        }
        return base + Math.min(point.offset, serialized.length);
      }
      if (point.type === 'element' && $isElementNode(node)) {
        const children = node.getChildren();
        let offset = base;
        const childCount = Math.min(point.offset, children.length);
        for (let index = 0; index < childCount; index += 1) {
          offset += serializedNodeLength(children[index]);
          if (rootLevel && index < children.length - 1) offset += 1;
        }
        return offset;
      }
    }
    if (!$isElementNode(node)) return null;
    const children = node.getChildren();
    let offset = base;
    for (let index = 0; index < children.length; index += 1) {
      const found = visit(children[index], offset);
      if (found !== null) return found;
      offset += serializedNodeLength(children[index]);
      if (rootLevel && index < children.length - 1) offset += 1;
    }
    return null;
  };
  return visit(root, 0, true);
}

function serializedPointAtOffset(target: number): SerializedPoint | null {
  const pointAtEnd = (node: LexicalNode): SerializedPoint | null => {
    if ($isTextNode(node)) {
      return {
        key: node.getKey(),
        offset: node.getTextContentSize(),
        type: 'text',
      };
    }
    if ($isElementNode(node)) {
      const last = node.getLastDescendant();
      if ($isTextNode(last)) {
        return {
          key: last.getKey(),
          offset: last.getTextContentSize(),
          type: 'text',
        };
      }
      return { key: node.getKey(), offset: node.getChildrenSize(), type: 'element' };
    }
    return null;
  };

  const visit = (node: LexicalNode, base: number, rootLevel = false): SerializedPoint | null => {
    if ($isTextNode(node)) {
      const serialized = nodeToMarkerText(node, []);
      const textLength = node.getTextContentSize();
      if ($isBeautifulMentionNode(node)) {
        if (target === base) return { key: node.getKey(), offset: 0, type: 'text' };
        if (target === base + serialized.length) {
          return { key: node.getKey(), offset: textLength, type: 'text' };
        }
        return null;
      }
      if (target >= base && target <= base + serialized.length) {
        return { key: node.getKey(), offset: target - base, type: 'text' };
      }
      return null;
    }
    if (!$isElementNode(node)) return null;
    const children = node.getChildren();
    let offset = base;
    if (target === offset) {
      if (!rootLevel) return { key: node.getKey(), offset: 0, type: 'element' };
      const first = children[0];
      if (!first) return null;
      return $isElementNode(first)
        ? { key: first.getKey(), offset: 0, type: 'element' }
        : visit(first, offset);
    }
    for (let index = 0; index < children.length; index += 1) {
      const childEnd = offset + serializedNodeLength(children[index]);
      if (target > offset && target < childEnd) {
        return visit(children[index], offset);
      }
      if (target === childEnd) {
        return pointAtEnd(children[index])
          ?? { key: node.getKey(), offset: index + 1, type: 'element' };
      }
      offset = childEnd;
      if (rootLevel && index < children.length - 1) {
        offset += 1;
        if (target === offset) {
          const next = children[index + 1];
          return $isElementNode(next)
            ? { key: next.getKey(), offset: 0, type: 'element' }
            : visit(next, offset);
        }
      }
    }
    return null;
  };
  return visit($getRoot(), 0, true);
}

function serializedRangeForNodes(nodes: LexicalNode[]): { start: number; end: number } | null {
  const selectedKeys = new Set(nodes.map((node) => node.getKey()));
  let start = Number.POSITIVE_INFINITY;
  let end = Number.NEGATIVE_INFINITY;
  const visit = (node: LexicalNode, base: number, rootLevel = false) => {
    const length = serializedNodeLength(node);
    if (selectedKeys.has(node.getKey())) {
      start = Math.min(start, base);
      end = Math.max(end, base + length);
      return;
    }
    if (!$isElementNode(node)) return;
    let offset = base;
    const children = node.getChildren();
    for (let index = 0; index < children.length; index += 1) {
      visit(children[index], offset);
      offset += serializedNodeLength(children[index]);
      if (rootLevel && index < children.length - 1) offset += 1;
    }
  };
  visit($getRoot(), 0, true);
  return Number.isFinite(start) && Number.isFinite(end) ? { start, end } : null;
}

// Enter submits — except Shift+Enter (newline), mid-IME composition (CJK), while
// the on-screen keyboard is open (mobile: Enter = newline, send via button), or
// while the mention menu is open (Enter picks the highlighted suggestion).
function EnterSubmitPlugin({
  onSubmit,
  menuOpenRef,
}: {
  onSubmit: () => void;
  menuOpenRef: React.MutableRefObject<boolean>;
}) {
  const [editor] = useLexicalComposerContext();
  useEffect(
    () =>
      editor.registerCommand(
        KEY_ENTER_COMMAND,
        (event: KeyboardEvent | null) => {
          if (!event || event.shiftKey) return false;
          if (isComposingKey(event)) return false;
          if (menuOpenRef.current || isSoftKeyboardOpen()) return false;
          event.preventDefault();
          onSubmit();
          return true;
        },
        COMMAND_PRIORITY_HIGH,
      ),
    [editor, onSubmit, menuOpenRef],
  );
  return null;
}

function EditablePlugin({ disabled }: { disabled: boolean }) {
  const [editor] = useLexicalComposerContext();
  // Voice completion restores focus in a sibling effect as soon as the draft
  // becomes editable again. A passive effect leaves the contenteditable
  // disabled for that render, so the browser ignores the focus request.
  useLayoutEffect(() => {
    editor.setEditable(!disabled);
  }, [editor, disabled]);
  return null;
}

// Intercept a paste that carries files (a clipboard screenshot, or a file copied
// in the OS file manager) and hand it to the composer's uploader instead of
// letting Lexical insert it as text — the editor sibling of the `+` picker and
// chat-page drag-drop. Registered at HIGH priority so it runs before Lexical's
// own (LOW/EDITOR) paste handling: a files paste is consumed here (return true),
// while a plain text / rich-text paste carries no files and falls through
// (return false) to normal text pasting. Reads the callback through a ref so the
// command registers once per editor and never churns on the composer's renders.
function PasteFilesPlugin({ onPasteFiles }: { onPasteFiles?: (files: File[]) => void }) {
  const [editor] = useLexicalComposerContext();
  const handlerRef = useLatestRef(onPasteFiles);
  useEffect(
    () =>
      editor.registerCommand(
        PASTE_COMMAND,
        (event) => {
          const handler = handlerRef.current;
          if (!handler) return false;
          // PASTE_COMMAND can also fire for non-clipboard (input/keyboard) paste
          // triggers; only a ClipboardEvent carries files.
          const clipboardData = event instanceof ClipboardEvent ? event.clipboardData : null;
          const files = filesFromClipboard(clipboardData);
          if (files.length === 0) return false;
          event.preventDefault();
          handler(files);
          return true;
        },
        COMMAND_PRIORITY_HIGH,
      ),
    [editor],
  );
  return null;
}

// Update tag for the mount-time draft seed, so OnChange can tell "restored a
// saved draft" apart from a real user edit (restoring must not re-persist).
const DRAFT_SEED_TAG = 'avibe-draft-seed';
const VOICE_PREVIEW_TAG = 'avibe-voice-preview';
const PROGRAMMATIC_CLEAR_TAG = 'avibe-programmatic-clear';

function BootstrapPlugin({
  autoFocus,
  initialText,
  bridgeRef,
  onReadyRef,
}: {
  autoFocus: boolean;
  initialText?: string | null;
  bridgeRef: Ref<MentionEditorHandle>;
  onReadyRef: React.RefObject<(() => void) | undefined>;
}) {
  const [editor] = useLexicalComposerContext();
  const { insertMention: insertBeautifulMention } = useBeautifulMentions();
  const seeded = useRef(false);
  const voicePreviewRef = useRef<{
    originalState: EditorState;
    insertion: VoiceInsertionSnapshot;
  } | null>(null);

  useImperativeHandle(
    bridgeRef,
    () => {
      const replaceCapturedSelection = (
        replacement: VoiceInsertionSnapshot,
        text: string,
        tag?: string | string[],
        insertion: VoiceInsertionSnapshot = replacement,
        keepEndVisible = false,
      ): VoiceInsertionSnapshot | null => {
        let inserted: VoiceInsertionSnapshot | null = null;
        editor.update(() => {
          const current = serializeCurrentEditor().text;
          const result = applyVoiceInsertionWithSnapshot(
            current,
            replacement,
            text,
            insertion,
          );
          if (result === null) return;
          const start = serializedPointAtOffset(replacement.start);
          const end = serializedPointAtOffset(replacement.end);
          if (!start || !end) return;
          const selection = $createRangeSelection();
          selection.anchor.set(start.key, start.offset, start.type);
          selection.focus.set(end.key, end.offset, end.type);
          $setSelection(selection);
          selection.insertText(result.insertion);
          // Lexical normally collapses an inserted range to its end, but the
          // editor may be blurred while voice transcription is finishing.
          // Rebuild the caret from the serialized insertion boundary so the
          // later focus return cannot restore the pre-voice selection.
          const caret = serializedPointAtOffset(result.snapshot.end);
          if (caret) {
            const caretSelection = $createRangeSelection();
            caretSelection.anchor.set(caret.key, caret.offset, caret.type);
            caretSelection.focus.set(caret.key, caret.offset, caret.type);
            $setSelection(caretSelection);
          }
          inserted = result.snapshot;
        }, {
          tag,
          onUpdate: () => {
            if (!keepEndVisible || inserted === null || inserted.end !== inserted.text.length) return;
            const root = editor.getRootElement();
            if (root !== null) root.scrollTop = root.scrollHeight;
          },
        });
        return inserted;
      };

      return {
        focus: () => {
          const root = editor.getRootElement();
          root?.focus({ preventScroll: true });
          editor.focus();
        },
        clear: (options) => {
          voicePreviewRef.current = null;
          const blur = options?.blur === true;
          editor.update(
            () => {
              const root = $getRoot();
              root.clear();
              root.append($createParagraphNode());
              // A range selection would be written back to the DOM, which focuses
              // the editor again (Lexical's $updateDOMSelection) and keeps the
              // soft keyboard up.
              if (blur) $setSelection(null);
            },
            { tag: PROGRAMMATIC_CLEAR_TAG },
          );
        },
        append: (text: string, separator = ' ') =>
          editor.update(() => {
            const root = $getRoot();
            const selection = root.selectEnd();
            const prefix = root.getTextContent().length > 0 ? separator : '';
            selection.insertText(`${prefix}${text}`);
          }),
        insertCarriedText: (text: string) =>
          editor.update(
            () => {
              $getRoot().selectEnd().insertRawText(text);
            },
            { discrete: true },
          ),
        captureSelection: () => editor.getEditorState().read(() => {
          const { text } = serializeCurrentEditor();
          const snapshotAt = (start: number, end: number) => voiceInsertionSnapshot(
            text,
            start,
            end,
            {
              left: visibleBoundaryAtOffset(start, 'left'),
              right: visibleBoundaryAtOffset(end, 'right'),
            },
          );
          const selection = $getSelection();
          if ($isNodeSelection(selection)) {
            const range = serializedRangeForNodes(selection.getNodes());
            if (range) return snapshotAt(range.start, range.end);
          }
          if (!$isRangeSelection(selection)) {
            return snapshotAt(text.length, text.length);
          }
          const anchor = serializedOffsetForPoint(selection.anchor);
          const focus = serializedOffsetForPoint(selection.focus);
          if (anchor === null || focus === null) {
            return snapshotAt(text.length, text.length);
          }
          return snapshotAt(Math.min(anchor, focus), Math.max(anchor, focus));
        }),
        replaceSelection: (snapshot, text) => replaceCapturedSelection(snapshot, text) !== null,
        showVoicePreview: (snapshot, text) => {
          if (!text.trim()) return voicePreviewRef.current !== null;
          const active = voicePreviewRef.current;
          const originalState = active?.originalState ?? editor.getEditorState();
          const insertion = replaceCapturedSelection(
            active?.insertion ?? snapshot,
            text,
            [VOICE_PREVIEW_TAG, HISTORIC_TAG],
            snapshot,
            true,
          );
          if (insertion === null) {
            voicePreviewRef.current = null;
            return false;
          }
          voicePreviewRef.current = { originalState, insertion };
          return true;
        },
        commitVoicePreview: (snapshot, text) => {
          const active = voicePreviewRef.current;
          const inserted = replaceCapturedSelection(
            active?.insertion ?? snapshot,
            text,
            HISTORY_PUSH_TAG,
            snapshot,
            true,
          );
          if (inserted !== null) voicePreviewRef.current = null;
          return inserted;
        },
        restoreVoicePreview: () => {
          const active = voicePreviewRef.current;
          if (active === null) return false;
          const current = editor.getEditorState().read(() => serializeCurrentEditor().text);
          voicePreviewRef.current = null;
          if (current !== active.insertion.text) return false;
          editor.setEditorState(active.originalState, { tag: HISTORIC_TAG });
          return true;
        },
        setText: (text: string, options) => {
          voicePreviewRef.current = null;
          const focus = options?.focus !== false;
          editor.update(() => {
            const root = $getRoot();
            root.clear();
            const paragraph = $createParagraphNode();
            root.append(paragraph);
            if (!text) return;
            if (focus) paragraph.selectStart().insertText(text);
            else {
              // No selection: one would be written to the DOM and focus the editor.
              paragraph.append($createTextNode(text));
              $setSelection(null);
            }
          });
        },
        seedText: (text: string) => {
          voicePreviewRef.current = null;
          editor.update(
            () => {
              const root = $getRoot();
              root.clear();
              const paragraph = $createParagraphNode();
              root.append(paragraph);
              if (text) paragraph.selectStart().insertText(text);
            },
            { tag: DRAFT_SEED_TAG },
          );
        },
        // Insert at the live selection (Lexical keeps it across DOM blur), then
        // focus so the user can keep typing. Produces the same node a typed
        // `#`/`@` pick does, so serialization (#<id> + references) is identical.
        insertMention: (trigger, value, data) =>
          insertBeautifulMention({ trigger, value, data: data ?? {}, focus: true }),
      };
    },
    [editor, insertBeautifulMention],
  );

  useEffect(() => {
    if (seeded.current) return;
    seeded.current = true;
    const raw = initialText ?? '';
    if (!raw.trim()) {
      if (autoFocus && !isTouchCapableDevice() && !isKeyboardCarried()) editor.focus();
      onReadyRef.current?.();
      return;
    }
    editor.update(
      () => {
        const root = $getRoot();
        root.clear();
        const paragraph = $createParagraphNode();
        root.append(paragraph);
        // v1: a restored draft seeds as plain text (markers render raw until
        // re-picked); the content is lossless for sending. Insert the raw draft so
        // intentional leading/trailing whitespace survives the round-trip.
        paragraph.selectStart().insertText(raw);
      },
      // Tagged so OnChange reports this as a seed, not a user edit.
      { tag: DRAFT_SEED_TAG },
    );
    if (autoFocus && !isTouchCapableDevice() && !isKeyboardCarried()) editor.focus();
    onReadyRef.current?.();
    // Only on mount.
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, []);

  return null;
}

// After a mention is inserted at the very END of the input, beautiful-mentions adds
// no trailing space and leaves the caret as a node-selection on the decorator chip
// (it only spaces when content follows). beautiful-mentions calls onMenuItemSelect
// BEFORE its insertion runs, so instead we react via a mutation listener that fires
// AFTER the node is inserted: append a trailing space and move the caret past it.
// Only the trailing-mention case is touched; mid-text insertions already get a space.
function MentionCaretFixPlugin() {
  const [editor] = useLexicalComposerContext();
  useEffect(
    () =>
      editor.registerMutationListener(
        BeautifulMentionNode,
        (mutations) => {
          let created = false;
          for (const mutation of mutations.values()) {
            if (mutation === 'created') created = true;
          }
          if (!created) return;
          editor.update(() => {
            const last = $getRoot().getLastDescendant();
            if ($isBeautifulMentionNode(last) && last.getNextSibling() === null) {
              const space = $createTextNode(' ');
              last.insertAfter(space);
              space.select(1, 1);
            }
          });
        },
        { skipInitialization: true },
      ),
    [editor],
  );
  return null;
}

// While a soft keyboard is open, the editor does not scroll the page to its
// caret: the page is pinned and the keyboard inset (useIosKeyboardInset) keeps
// the composer above the keyboard. On iOS, Lexical's scroll-into-view counts the
// keyboard's pan twice — it takes the visible band as
// [visualViewport.offsetTop, + height] while the caret's rect already has that
// pan applied — so the first keystroke after the keyboard opened scrolled the
// page up by most of the pan (73.5 px on the owner's iPhone) and the composer
// dropped under the keyboard until the inset caught up. A desktop, or a touch
// screen on a hardware keyboard, keeps Lexical's scrolling to the caret.
//
// The tag rides on the update that edits the text (typing, an IME's
// composition, a paste, a new line, a deletion): a transform adds it inside that
// very update, on the text that changed or on the paragraph whose content did
// (a node removed or inserted, a line break).
//
// The tag also skips the editor's own scroll (its box is max-h-40 and scrolls),
// so after a pinned update the caret is brought into sight inside that box, and
// never past it.
function KeyboardPinnedPagePlugin() {
  const [editor] = useLexicalComposerContext();
  useEffect(() => {
    let pinned = false;
    const pin = () => {
      if (!isSoftKeyboardOpen()) return;
      pinned = true;
      $addUpdateTag(SKIP_SCROLL_INTO_VIEW_TAG);
    };
    const unregisterText = editor.registerNodeTransform(TextNode, pin);
    const unregisterParagraph = editor.registerNodeTransform(ParagraphNode, pin);
    const unregisterUpdate = editor.registerUpdateListener(({ tags }) => {
      if (!pinned || !tags.has(SKIP_SCROLL_INTO_VIEW_TAG)) return;
      pinned = false;
      const root = editor.getRootElement();
      if (root) revealCaretInside(root);
    });
    return () => {
      unregisterText();
      unregisterParagraph();
      unregisterUpdate();
    };
  }, [editor]);
  return null;
}

/** Scroll ``root`` (and nothing else) so the caret is inside its box. */
function revealCaretInside(root: HTMLElement) {
  const selection = root.ownerDocument.getSelection();
  const node = selection?.focusNode ?? null;
  if (!selection || !node || !root.contains(node)) return;
  const range = root.ownerDocument.createRange();
  range.setStart(node, selection.focusOffset);
  let caret = range.getBoundingClientRect();
  if (caret.top === 0 && caret.bottom === 0) {
    // A caret between elements (after a line break) has no box of its own: use
    // its neighbour's.
    const near = node.childNodes[selection.focusOffset - 1] ?? node.childNodes[selection.focusOffset] ?? node;
    range.selectNode(near === root ? root.lastChild ?? root : near);
    caret = range.getBoundingClientRect();
  }
  const box = root.getBoundingClientRect();
  if (caret.bottom > box.bottom) root.scrollTop += caret.bottom - box.bottom;
  else if (caret.top < box.top) root.scrollTop -= box.top - caret.top;
}

// Voice/dictation IMEs (e.g. Typeless) "replace" a selection by deleting it and
// re-inserting the full multi-paragraph result as ONE `insertText` whose `data`
// carries newlines. In PlainText Lexical, when the editor isn't cleanly empty
// Lexical can decline to control that insert and let the browser perform it — the
// browser splits the text into block elements, and PlainText's DOM→state
// reconciliation then keeps only the FIRST block, silently dropping every later
// paragraph (intermittently, depending on the IME's delete/re-insert race).
// Capture the multi-line `insertText` before Lexical/the browser handle it and
// insert it ourselves via insertRawText (proper LineBreakNodes), which is
// lossless. Registered on the document in the capture phase so it runs ahead of
// Lexical's own root beforeinput listener; stopPropagation prevents a double
// insert.
//
// Three guards keep us from ever swallowing input we wouldn't faithfully re-insert:
//   • only `insertText` — NOT `insertReplacementText`, whose getTargetRanges() may
//     differ from the selection (autocorrect/spellcheck), which would land the
//     text at the wrong spot;
//   • only when `event.cancelable` — a non-cancelable beforeinput ignores
//     preventDefault, so taking over would double-insert alongside the native edit;
//   • only when a RangeSelection can receive it — otherwise (e.g. a node-selected
//     mention chip) defer to the normal path so the text is never dropped.
function MultilineInsertFixPlugin() {
  const [editor] = useLexicalComposerContext();
  useEffect(() => {
    const onBeforeInput = (event: InputEvent) => {
      if (event.inputType !== 'insertText' || !event.cancelable) return;
      const text = event.data ?? '';
      if (!text.includes('\n')) return;
      const root = editor.getRootElement();
      const target = event.target as Node | null;
      if (!root || !target || !(root === target || root.contains(target))) return;
      // Confirm a range selection can take the insert BEFORE cancelling the default,
      // so non-range selections fall through to the normal path instead of dropping.
      if (!editor.getEditorState().read(() => $isRangeSelection($getSelection()))) return;
      event.preventDefault();
      event.stopPropagation();
      editor.update(() => {
        const selection = $getSelection();
        if ($isRangeSelection(selection)) selection.insertRawText(text);
      });
    };
    document.addEventListener('beforeinput', onBeforeInput, true);
    return () => document.removeEventListener('beforeinput', onBeforeInput, true);
  }, [editor]);
  return null;
}

// The list's least distance from either screen edge, and the cap on its width.
const MENU_EDGE_GAP = 8;

/**
 * Keeps the picker whole on screen horizontally. It opens at the caret, so typed
 * near the right edge of a phone it would run off the screen: shift it left as
 * far as it needs, never past the left edge. Lexical's own clamp measures the
 * menu once, before its results render, and not again as the caret moves, so it
 * cannot do this. The shift is recomputed whenever the list resizes (results
 * arrive), its anchor moves (the caret), or the viewport changes, and is derived
 * from the unshifted position each time, so it never compounds. Horizontal only:
 * see MentionMenu for why the vertical side is not measured.
 */
function useWithinViewport(ref: React.RefObject<HTMLElement | null>) {
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return undefined;
    let shift = 0;
    const place = () => {
      const rect = element.getBoundingClientRect();
      const viewport = window.visualViewport;
      const minLeft = (viewport?.offsetLeft ?? 0) + MENU_EDGE_GAP;
      const maxRight = (viewport ? viewport.offsetLeft + viewport.width : document.documentElement.clientWidth) - MENU_EDGE_GAP;
      const left = rect.left - shift;
      const right = rect.right - shift;
      let next = right > maxRight ? maxRight - right : 0;
      if (left + next < minLeft) next = minLeft - left;
      if (Math.abs(next - shift) < 0.5) return;
      shift = next;
      element.style.translate = shift ? `${shift}px 0` : '';
    };
    place();
    const resized = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(place);
    resized?.observe(element);
    // The anchor is the element Lexical moves to the caret on every keystroke.
    const moved = element.parentElement && typeof MutationObserver !== 'undefined'
      ? new MutationObserver(place)
      : null;
    if (moved && element.parentElement) moved.observe(element.parentElement, { attributes: true, attributeFilter: ['style'] });
    window.addEventListener('resize', place);
    window.visualViewport?.addEventListener('resize', place);
    return () => {
      resized?.disconnect();
      moved?.disconnect();
      window.removeEventListener('resize', place);
      window.visualViewport?.removeEventListener('resize', place);
    };
  }, [ref]);
}

const MentionMenu = forwardRef<HTMLUListElement, BeautifulMentionsMenuProps>(
  ({ loading: _loading, children, ...props }, forwardedRef) => {
    const ref = useRef<HTMLUListElement | null>(null);
    useWithinViewport(ref);
    return (
    // Always open ABOVE the caret as an out-of-flow overlay — the chat composer is
    // pinned to the viewport bottom. Pinning the BOTTOM edge to the anchor (caret)
    // means the list grows UPWARD as async results load, with no reposition or
    // flicker. `!important` beats the inline `top` LexicalTypeaheadMenuPlugin writes
    // on the menu element for measurement. We deliberately do NOT measure room to
    // "drop down": on mobile that re-ran on every async-results re-render and
    // intermittently flipped the list below the input (visualViewport vs layout-rect
    // timing). The plugin's own flip needs a 1–2 item list AND a tall multiline
    // composer to trigger, which our 5–8 item menus effectively never hit.
    <ul
      ref={(node) => {
        ref.current = node;
        if (typeof forwardedRef === 'function') forwardedRef(node);
        else if (forwardedRef) forwardedRef.current = node;
      }}
      data-mention-picker
      // Never wider than the screen less its gaps, so the shift above can always fit it.
      className="absolute left-0 z-50 mb-4 !bottom-full !top-auto max-h-64 min-w-[min(15rem,calc(100vw-1rem))] max-w-[calc(100vw-1rem)] list-none overflow-y-auto overflow-x-hidden rounded-md border border-edge bg-popover p-1 text-text shadow-elevation-2"
      {...props}
    >
      {children}
    </ul>
    );
  },
);
MentionMenu.displayName = 'MentionMenu';

const MentionMenuItem = forwardRef<HTMLLIElement, BeautifulMentionsMenuItemProps>(
  (
    {
      selected,
      item,
      itemValue: _itemValue,
      label: _label,
      sessionId: _sessionId,
      untitled: _untitled,
      partner: _partner,
      agentBackend: _agentBackend,
      kind: _kind,
      handle: _handle,
      address: _address,
      hasName: _hasName,
      groupLabel: _groupLabel,
      agentId: _agentId,
      backend: _backend,
      groupStart: _groupStart,
      ...props
    },
    ref,
  ) => {
    const { t } = useTranslation();
    const data = (item.data ?? {}) as Record<string, string | number | boolean | null>;
    const isBot = item.trigger === '@' && data.kind === 'bot';
    const isMail = item.trigger === '@' && data.kind === 'mail';
    const groupLabel = typeof data.groupLabel === 'string' && data.groupLabel ? data.groupLabel : null;
    const mailAddress = isMail && typeof data.address === 'string' ? data.address : '';
    const mailHasName = isMail && data.hasName !== false;
    // Agents show their backend as a secondary hint; sessions show only the title.
    const secondary = item.trigger === '@' && !isBot && !isMail && data.backend != null ? String(data.backend) : '';
    const row = (
      <li
        ref={ref}
        className={cn(
          'flex cursor-pointer select-none items-center gap-2 rounded-sm px-2 py-1.5 text-sm outline-none',
          selected ? 'bg-accent/10 text-accent-ink' : 'text-text',
          // A hairline separates groups unless a group heading above already drew it.
          !groupLabel && data.groupStart === true && 'relative mt-1.5 before:absolute before:inset-x-1 before:-top-1 before:h-px before:bg-border',
        )}
        {...props}
      >
        {isBot ? (
          <MentionBotAvatar handle={String(data.handle ?? '')} name={item.value} inList />
        ) : isMail ? (
          // ui/design: chat/at-mention-contacts/desktop
          <span
            aria-hidden="true"
            className="flex size-[18px] shrink-0 items-center justify-center rounded-full bg-wash text-[10px] font-medium text-muted"
          >
            {monogramInitial(item.value)}
          </span>
        ) : item.trigger === '@' && data.backend != null ? (
          <BackendAvatar backend={String(data.backend) as BackendId} size={16} className="size-4 shrink-0 text-muted" />
        ) : item.trigger === '#' ? (
          // ui/design: chat/topic-mention-picker/desktop
          <TopicFace
            topic={{
              partner: typeof data.partner === 'string' && data.partner ? data.partner : null,
              agent_backend: typeof data.agentBackend === 'string' && data.agentBackend ? data.agentBackend : null,
            }}
            size={18}
          />
        ) : (
          <span className="shrink-0 text-muted">{item.trigger}</span>
        )}
        <span
          className={cn(
            'min-w-0 truncate',
            item.trigger === '#' && 'max-w-80',
            isMail && !mailHasName && 'font-mono text-[13px]',
          )}
        >
          {item.value}
        </span>
        {isBot ? (
          <span className="ml-auto shrink-0 font-mono text-xs text-muted">{t('bots.handle', { handle: String(data.handle ?? '') })}</span>
        ) : isMail && mailHasName && mailAddress ? (
          <span className="ml-auto max-w-[12rem] shrink-0 truncate font-mono text-xs text-muted">{mailAddress}</span>
        ) : secondary ? (
          <span className="ml-auto shrink-0 text-xs text-muted">{secondary}</span>
        ) : null}
      </li>
    );
    if (!groupLabel) return row;
    return (
      <>
        <li
          role="presentation"
          aria-hidden="true"
          onMouseDown={(event) => event.preventDefault()}
          className={cn(
            'select-none px-2 pb-1 text-[11px] font-medium text-muted',
            data.groupStart === true ? 'mt-1.5 border-t border-border pt-2' : 'pt-1',
          )}
        >
          {groupLabel}
        </li>
        {row}
      </>
    );
  },
);
MentionMenuItem.displayName = 'MentionMenuItem';

/** A Bot's avatar in the `@` list (among the others) or a chip, read live so it follows edits. */
const MentionBotAvatar: React.FC<{ handle: string; name: string; size?: number; inList?: boolean }> = ({ handle, name, size = 18, inList }) => {
  const { botForHandle } = useBots();
  return <BotAvatar avatar={botForHandle(handle)?.avatar ?? null} name={name} size={size} inList={inList} />;
};

// The chip a picked mention becomes. A Bot's chip carries its avatar beside the
// display name (D3); every other chip renders exactly as the default node did.
const MentionChip = forwardRef<HTMLSpanElement, BeautifulMentionComponentProps<Record<string, string | number | boolean | null>>>(
  ({ trigger, value, data, children, className, ...rest }, ref) => {
    if (trigger === '@' && data?.kind === 'bot' && typeof data.handle === 'string') {
      return (
        <span ref={ref} className={cn(className, 'inline-flex items-center gap-1 pl-0.5 align-bottom')} {...rest}>
          <MentionBotAvatar handle={data.handle} name={value} size={14} />
          <span>{children}</span>
        </span>
      );
    }
    return (
      <span ref={ref} className={className} {...rest}>
        {children}
      </span>
    );
  },
);
MentionChip.displayName = 'MentionChip';

const MENTION_TRIGGERS = ['@', '#'];

// One custom node class per app (the library keeps it as a singleton), so the
// replacement is built once at module load rather than per editor.
const MENTION_NODES = createBeautifulMentionNode(MentionChip);

// A Lexical-backed text input with `@` (agent) / `#` (session) inline-chip
// mentions. Owns only the editor; the surrounding composer shell (send button,
// attachment chips, voice) stays in Composer.
export const MentionEditor = memo(forwardRef<MentionEditorHandle, MentionEditorProps>(function MentionEditor(
  {
    placeholder,
    disabled = false,
    autoFocus = false,
    initialText = null,
    className,
    onChange,
    onSubmit,
    onSearchAgents,
    onSearchSessions,
    onPasteFiles,
    onReady,
  },
  ref,
) {
  const { t } = useTranslation();
  const tRef = useLatestRef(t);
  const menuOpenRef = useRef(false);
  const searchSeqRef = useRef(0);
  const latestSearchPromiseRef = useRef<Promise<BeautifulMentionsItem[]>>(Promise.resolve([]));
  const onChangeRef = useLatestRef(onChange);
  const onSubmitRef = useLatestRef(onSubmit);
  const onSearchAgentsRef = useLatestRef(onSearchAgents);
  const onSearchSessionsRef = useLatestRef(onSearchSessions);
  const onPasteFilesRef = useLatestRef(onPasteFiles);
  const onReadyRef = useLatestRef(onReady);

  const handleChange = useCallback(
    (state: EditorState, _editor: unknown, tags: Set<string>) => {
      const { text, references } = serializeEditorState(state);
      onChangeRef.current(
        text,
        references,
        tags.has(DRAFT_SEED_TAG),
        tags.has(VOICE_PREVIEW_TAG),
        tags.has(PROGRAMMATIC_CLEAR_TAG),
      );
    },
    [onChangeRef],
  );

  const handleSubmit = useCallback(() => {
    onSubmitRef.current();
  }, [onSubmitRef]);

  const hasPasteFiles = Boolean(onPasteFiles);
  const handlePasteFiles = useCallback(
    (files: File[]) => {
      onPasteFilesRef.current?.(files);
    },
    [onPasteFilesRef],
  );

  const handleMenuOpen = useCallback(() => {
    menuOpenRef.current = true;
  }, []);
  const handleMenuClose = useCallback(() => {
    menuOpenRef.current = false;
  }, []);

  const onSearch = useCallback(
    async (trigger: string, queryString?: string | null): Promise<BeautifulMentionsItem[]> => {
      const seq = ++searchSeqRef.current;
      const run = async (): Promise<BeautifulMentionsItem[]> => {
        const query = (queryString ?? '').trim();
        if (trigger === '@') {
          const results = await onSearchAgentsRef.current(query);
          const hasBots = results.some((result) => result.kind === 'bot');
          const hasMail = results.some((result) => result.kind === 'mail');
          let firstMail = true;
          let firstAgent = true;
          return results.map((result): BeautifulMentionsItem => {
            if (result.kind === 'bot') {
              return { value: result.display_name, kind: 'bot', handle: result.handle };
            }
            if (result.kind === 'mail') {
              const groupStart = hasBots && firstMail;
              const groupLabel = firstMail ? tRef.current('contacts.title') : null;
              firstMail = false;
              return {
                value: result.display_name,
                kind: 'mail',
                address: result.address,
                hasName: result.has_name !== false,
                groupStart,
                groupLabel,
              };
            }
            const groupStart = (hasBots || hasMail) && firstAgent;
            firstAgent = false;
            return {
              value: result.name,
              kind: 'agent',
              agentId: result.agent_id ?? null,
              backend: result.backend ?? null,
              groupStart,
            };
          });
        }
        if (trigger === '#') {
          const sessions = await onSearchSessionsRef.current(query);
          return sessions.slice(0, 12).map((s): BeautifulMentionsItem => {
            const title = s.title?.trim() ?? '';
            const face = {
              partner: s.partner ?? null,
              agentBackend: s.agent_backend ?? null,
            };
            if (title) return { value: title, sessionId: s.session_id, ...face };
            return { value: tRef.current('workbench.untitledSession'), sessionId: s.session_id, untitled: true, ...face };
          });
        }
        return [];
      };

      const own = run();
      latestSearchPromiseRef.current = own;
      const settleLatest = async (): Promise<BeautifulMentionsItem[]> => {
        let latestSeq = searchSeqRef.current;
        let latest = latestSearchPromiseRef.current;
        for (;;) {
          try {
            const settled = await latest;
            if (latestSeq === searchSeqRef.current) return settled;
          } catch (err) {
            if (latestSeq === searchSeqRef.current) throw err;
          }
          latestSeq = searchSeqRef.current;
          latest = latestSearchPromiseRef.current;
        }
      };
      try {
        const result = await own;
        if (seq !== searchSeqRef.current) return await settleLatest();
        return result;
      } catch (error) {
        if (seq !== searchSeqRef.current) return await settleLatest();
        throw error;
      }
    },
    [onSearchAgentsRef, onSearchSessionsRef, tRef],
  );

  // Lexical reads `initialConfig` once, at mount; a fresh object on later
  // renders would be ignored anyway. A lazy `useState` initializer is the
  // render-safe way to spell "compute once per instance" — `useRef({…}).current`
  // rebuilt the object on every render only to throw it away, and reading
  // `.current` during render is what `react-hooks/refs` warns about.
  const [initialConfig] = useState(() => ({
    namespace: 'avibe-mention-composer',
    theme: { beautifulMentions: MENTION_THEME },
    nodes: [...MENTION_NODES],
    editable: !disabled,
    onError: (error: Error) => {
      // Surface in dev; never throw out of the editor and wipe the box.
      console.error('[MentionEditor]', error);
    },
  }));

  return (
    <div className={cn('relative', className)}>
      <LexicalComposer initialConfig={initialConfig}>
        <PlainTextPlugin
          contentEditable={
            <ContentEditable
              className="max-h-40 min-h-9 w-full overflow-y-auto whitespace-pre-wrap break-words bg-transparent py-2 text-[13px] leading-5 text-foreground outline-none"
              aria-label={placeholder}
              spellCheck
            />
          }
          placeholder={
            <div className="pointer-events-none absolute left-0 top-2 select-none text-[13px] leading-5 text-muted">
              {placeholder}
            </div>
          }
          ErrorBoundary={LexicalErrorBoundary}
        />
        <HistoryPlugin />
        <OnChangePlugin onChange={handleChange} ignoreSelectionChange />
        <BeautifulMentionsPlugin
          triggers={MENTION_TRIGGERS}
          onSearch={onSearch}
          searchDelay={150}
          menuItemLimit={24}
          // Allow `@`/`#` after a word boundary without a leading space (including
          // CJK, which has no inter-word spaces) but NOT inside a Latin word / number
          // / `_` token, so ordinary text like `name@host` or `C#` doesn't open the
          // picker mid-token (Codex P2).
          preTriggerChars={'[^\\sA-Za-z0-9_]'}
          // Only Agents/Sessions returned by onSearch may become chips — no
          // user-created (unresolved) mentions (the picker-selected-only contract).
          creatable={false}
          insertOnBlur={false}
          showCurrentMentionsAsSuggestions={false}
          menuComponent={MentionMenu}
          menuItemComponent={MentionMenuItem}
          menuAnchorClassName="z-50"
          onMenuOpen={handleMenuOpen}
          onMenuClose={handleMenuClose}
        />
        <EnterSubmitPlugin onSubmit={handleSubmit} menuOpenRef={menuOpenRef} />
        <EditablePlugin disabled={disabled} />
        <PasteFilesPlugin onPasteFiles={hasPasteFiles ? handlePasteFiles : undefined} />
        <MultilineInsertFixPlugin />
        <KeyboardPinnedPagePlugin />
        <BootstrapPlugin autoFocus={autoFocus} initialText={initialText} bridgeRef={ref} onReadyRef={onReadyRef} />
        <MentionCaretFixPlugin />
      </LexicalComposer>
    </div>
  );
}));
