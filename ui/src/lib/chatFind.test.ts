import { describe, expect, it } from 'vitest';

import type { WorkbenchMessage } from '@/context/ApiContext';

import {
  buildLocalFindMatches,
  countSubstringMatches,
  findFlatIndexForAnchor,
  mergeFindMatches,
  pickInitialFlatIndex,
  rehypeFindHighlights,
  resolveMatchAtIndex,
  splitTextForFind,
  stepFindIndex,
  stripHiddenMarkdownUrls,
  totalFindMatches,
} from './chatFind';

const msg = (
  id: string,
  text: string,
  over: Partial<WorkbenchMessage> = {},
): WorkbenchMessage => ({
  id,
  scope_id: 'avibe::project::proj_1',
  session_id: 'ses_1',
  platform: 'avibe',
  author: 'user',
  type: 'user',
  source: 'user',
  author_id: 'local',
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text,
  content: {},
  metadata: {},
  created_at: '2026-11-29T10:00:00Z',
  updated_at: '2026-11-29T10:00:00Z',
  delivered_at: '2026-11-29T10:00:00Z',
  read_at: null,
  ...over,
});

describe('chatFind matching and indexing', () => {
  it('counts non-overlapping case-insensitive occurrences and ignores hidden Markdown URLs & result footers', () => {
    expect(countSubstringMatches('Release before RELEASE', 'release')).toBe(2);
    expect(countSubstringMatches('aaaa', 'aa')).toBe(2);
    expect(stripHiddenMarkdownUrls('See [docs](https://x.test/release) and ![img](/api/media/release)')).toBe(
      'See docs and ',
    );
    expect(stripHiddenMarkdownUrls('Keep `release` and https://x.test/release')).toBe(
      'Keep `release` and https://x.test/release',
    );

    const rows: WorkbenchMessage[] = [
      msg('m1', 'See [docs](https://x.test/release)'),
      msg('m2', 'Done.\n\n✅ ⏱️ 8s · 🪙 1.2k tok', {
        author: 'agent',
        type: 'result',
        content: { result_footer: '✅ ⏱️ 8s · 🪙 1.2k tok' },
      }),
      msg('m3', 'Hidden harness release prompt', {
        author: 'harness',
        type: 'harness',
        source: 'harness',
      }),
      msg('m4', 'Visible release notes for 3.2.10 release', {
        author: 'agent',
        type: 'result',
      }),
    ];

    expect(buildLocalFindMatches(rows, 'release', true)).toEqual([
      { message_id: 'm3', count: 1 },
      { message_id: 'm4', count: 2 },
    ]);
    expect(buildLocalFindMatches(rows, 'release', false)).toEqual([
      { message_id: 'm4', count: 2 },
    ]);
    expect(buildLocalFindMatches(rows, '1.2k tok', true)).toEqual([]);
  });

  it('merges full-history server matches with loaded live matches and preserves chronological order', () => {
    const server = [
      { message_id: 'old_1', count: 2 },
      { message_id: 'loaded_1', count: 1 },
      { message_id: 'loaded_2', count: 3 },
    ];
    const local = [
      { message_id: 'loaded_1', count: 1 },
      { message_id: 'loaded_2', count: 2 }, // live DOM count wins for loaded row
      { message_id: 'live_new', count: 1 }, // brand-new streamed row appended
    ];
    const loadedIds = new Set(['loaded_1', 'loaded_2', 'live_new']);

    const merged = mergeFindMatches(server, local, loadedIds);
    expect(merged).toEqual([
      { message_id: 'old_1', count: 2 },
      { message_id: 'loaded_1', count: 1 },
      { message_id: 'loaded_2', count: 2 },
      { message_id: 'live_new', count: 1 },
    ]);
    expect(totalFindMatches(merged)).toBe(6);

    expect(resolveMatchAtIndex(merged, 0)).toEqual({
      messageId: 'old_1',
      occurrenceInMessage: 0,
      globalIndex: 1,
    });
    expect(resolveMatchAtIndex(merged, 4)).toEqual({
      messageId: 'loaded_2',
      occurrenceInMessage: 1,
      globalIndex: 5,
    });
    expect(findFlatIndexForAnchor(merged, { messageId: 'loaded_2', occurrenceInMessage: 1 })).toBe(4);
  });

  it('picks the newest loaded match first, falls back to newest unloaded match, and wraps cleanly', () => {
    const matches = [
      { message_id: 'old_1', count: 2 },
      { message_id: 'loaded_1', count: 2 },
    ];
    expect(pickInitialFlatIndex(matches, new Set(['loaded_1']))).toBe(3);
    expect(pickInitialFlatIndex([{ message_id: 'old_1', count: 2 }], new Set(['loaded_1']))).toBe(1);
    expect(stepFindIndex(0, 4, -1)).toBe(3);
    expect(stepFindIndex(3, 4, 1)).toBe(0);
    expect(stepFindIndex(-1, 0, 1)).toBe(-1);
  });

  it('splits plain text and highlights across inline Markdown spans while skipping mention/secret links', () => {
    expect(splitTextForFind('One release, two RELEASE', 'release', 1)).toEqual([
      { text: 'One ', kind: 'plain' },
      { text: 'release', kind: 'match' },
      { text: ', two ', kind: 'plain' },
      { text: 'RELEASE', kind: 'active' },
    ]);

    const tree = {
      type: 'root',
      children: [
        {
          type: 'element',
          tagName: 'p',
          children: [
            { type: 'element', tagName: 'strong', children: [{ type: 'text', value: 'Release' }] },
            { type: 'text', value: ' notes and ' },
            {
              type: 'element',
              tagName: 'a',
              properties: { href: 'avibe-mention:session:ses1' },
              children: [{ type: 'text', value: 'Release notes' }],
            },
          ],
        },
      ],
    };

    rehypeFindHighlights('release notes', 0)()(tree);
    const p = tree.children[0];
    const strongMark = p.children[0].children[0] as { tagName?: string; properties?: Record<string, unknown>; children?: Array<{ value?: string }> };
    const plainMark = p.children[1] as { tagName?: string; properties?: Record<string, unknown>; children?: Array<{ value?: string }> };
    const mentionLink = p.children[3] as { tagName?: string; children?: Array<{ type: string; value?: string }> };

    expect(strongMark.tagName).toBe('mark');
    expect(strongMark.properties?.['data-chat-find-mark']).toBe('active');
    expect(strongMark.children?.[0]?.value).toBe('Release');
    expect(plainMark.tagName).toBe('mark');
    expect(plainMark.properties?.['data-chat-find-mark']).toBe('active');
    expect(plainMark.children?.[0]?.value).toBe(' notes');
    // Mention chip anchor stayed untouched.
    expect(mentionLink.tagName).toBe('a');
    expect(mentionLink.children?.[0]?.type).toBe('text');
  });
});
